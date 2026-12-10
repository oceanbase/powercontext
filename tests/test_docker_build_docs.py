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

"""Contract for the documented Docker builds from checkouts and source archives.

``git archive`` exports carry no Git metadata, so Hatchling cannot resolve the package
version inside the extracted archive. The Docker README and deployment guide must show
how to resolve the version in a Git checkout and pass it explicitly to the archive build,
and the documented examples must stop with a clear error instead of building with an
empty ``POWERCONTEXT_VERSION``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_DOCS = (
    _ROOT / "docker" / "README.md",
    _ROOT / "docs" / "en" / "docs" / "operate" / "deploy-server.md",
    _ROOT / "docs" / "zh" / "docs" / "operate" / "deploy-server.md",
)
_ARCHIVE_HEADING = re.compile(r"^#{2,4} [^\n]*(?:source archive|源码归档)")
_HEADING = re.compile(r"^#{1,4} ")
_BASH_BLOCK = re.compile(r"```bash\n(.*?)```", re.DOTALL)
_ARCHIVE_GUARD = re.compile(r'test -n "\$\{POWERCONTEXT_VERSION\}" \|\| \{\n.*?\n\}', re.DOTALL)


def _ids(doc: Path) -> str:
    return doc.relative_to(_ROOT).as_posix()


def _archive_commands(doc: Path) -> str:
    lines = doc.read_text(encoding="utf-8").splitlines()
    start = next((index for index, line in enumerate(lines) if _ARCHIVE_HEADING.match(line)), None)
    assert start is not None, f"{_ids(doc)} does not document building from a source archive without .git"

    section: list[str] = []
    in_fence = False
    for line in lines[start + 1 :]:
        if line.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and _HEADING.match(line):
            break
        section.append(line)

    block = _BASH_BLOCK.search("\n".join(section))
    assert block is not None, f"{_ids(doc)} source-archive section has no bash example"
    return block[1]


@pytest.mark.parametrize("doc", _DOCS, ids=_ids)
def test_documented_source_archive_build_uses_an_explicit_version(doc: Path) -> None:
    commands = _archive_commands(doc)

    assert "git archive" in commands
    assert '--build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}"' in commands
    assert _ARCHIVE_GUARD.search(commands) is not None


@pytest.mark.parametrize("doc", _DOCS, ids=_ids)
def test_documented_checkout_build_stops_when_automatic_version_resolution_fails(doc: Path) -> None:
    blocks = _BASH_BLOCK.findall(doc.read_text(encoding="utf-8"))
    checkout = next((block for block in blocks if "hatchling version" in block), None)
    assert checkout is not None, f"{_ids(doc)} does not document the automatic Git version resolution"
    assert "hatchling version) || {" in checkout
    assert "exit 1" in checkout


def test_documented_archive_guard_stops_without_a_version(tmp_path: Path) -> None:
    guard = _ARCHIVE_GUARD.search(_archive_commands(_DOCS[0]))
    assert guard is not None
    bash = shutil.which("bash")
    assert bash is not None

    environment = os.environ.copy()
    environment.pop("POWERCONTEXT_VERSION", None)
    missing = subprocess.run(
        [bash, "-c", guard[0]],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert missing.returncode == 1
    assert "POWERCONTEXT_VERSION" in missing.stderr

    environment["POWERCONTEXT_VERSION"] = "1.2.3"
    provided = subprocess.run(
        [bash, "-c", guard[0]],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert provided.returncode == 0
