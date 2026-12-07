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

"""Contract for the knowledge-base install guides.

The install snippet is copy-pasteable and is also the documented upgrade path, so running it
again must update an existing plugin directory in place. Copying the directory itself with
``cp -R`` nests it under ``knowledge-base/knowledge-base/`` on the second run; copying its
contents avoids that. This test extracts and executes the mkdir/copy commands from each guide.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_GUIDES = (
    _ROOT / "docs" / "en" / "docs" / "workflows" / "knowledge-base.md",
    _ROOT / "docs" / "zh" / "docs" / "workflows" / "knowledge-base.md",
)
_BASH_BLOCK = re.compile(r"```bash\n(.*?)```", re.DOTALL)
_COPY_LINE = re.compile(r"^(?:cp -R|rsync -a) .*knowledge-base")


def _install_commands(guide: Path) -> list[str]:
    commands: list[str] = []
    for block in _BASH_BLOCK.findall(guide.read_text(encoding="utf-8")):
        lines = [line.strip() for line in block.splitlines()]
        if not any(_COPY_LINE.match(line) for line in lines):
            continue
        commands.extend(line for line in lines if line.startswith("mkdir -p") or _COPY_LINE.match(line))
    assert commands, f"{guide} does not document how to install the plugin"
    return commands


@pytest.mark.parametrize("guide", _GUIDES, ids=lambda path: path.parent.parent.parent.name)
def test_documented_install_updates_plugin_in_place(guide: Path, tmp_path: Path) -> None:
    checkout = tmp_path / "repo"
    source = checkout / "plugins" / "knowledge-base"
    (source / "pc_knowledge_base").mkdir(parents=True)
    (source / "ui").mkdir()
    (source / ".pluginignore").write_text("frontend/\n", encoding="utf-8")
    (source / "plugin.py").write_text("first\n", encoding="utf-8")

    bash = shutil.which("bash")
    assert bash is not None
    env = {
        **os.environ,
        "PWD": str(checkout),
        "POWERCONTEXT_SERVER_PLUGINS_DIR": str(checkout / ".powercontext" / "kb-demo" / "plugins"),
    }
    script = "\n".join(_install_commands(guide))

    subprocess.run([bash, "-c", script], cwd=checkout, env=env, check=True, capture_output=True, text=True)
    (source / "plugin.py").write_text("second\n", encoding="utf-8")
    subprocess.run([bash, "-c", script], cwd=checkout, env=env, check=True, capture_output=True, text=True)

    installed = checkout / ".powercontext" / "kb-demo" / "plugins" / "knowledge-base"
    assert (installed / "plugin.py").read_text(encoding="utf-8") == "second\n"
    assert (installed / ".pluginignore").read_text(encoding="utf-8") == "frontend/\n"
    assert not (installed / "knowledge-base").exists()


def test_obsolete_frontend_knowledge_base_ownership_references_removed() -> None:
    codeowners = (_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    maintainers = (_ROOT / "MAINTAINERS.md").read_text(encoding="utf-8")
    assert "/frontend/knowledge-base/" not in codeowners
    assert "frontend/knowledge-base/" not in maintainers
