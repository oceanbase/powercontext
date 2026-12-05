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

"""Code context is historical content after preparation, including real file changes."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

from powercontext.builtin.code import CodeConfig, CodeRepositoryConfig, CodeService
from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    BuiltinConfig,
    ContextAssembly,
    InferenceConfig,
    PrepareContextRequest,
    PreparedContext,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.context_check import CheckContextBeforeSend, ModelJsonPayload
from powercontext.builtin.scope import ScopeDraft

FILES = {
    "src/sample/__init__.py": "from .budget import fit\n",
    "src/sample/budget.py": 'def fit(value):\n    """Budget bytes."""\n    return value\n',
    "src/sample/api.py": "from . import fit as trim\n\ndef prepare(value):\n    return trim(value)\n",
    "README.md": "Sample repository.\n",
}


def _git(root: Path, *arguments: str) -> None:
    executable = shutil.which("git")
    assert executable
    subprocess.run([executable, "-C", str(root), *arguments], check=True, capture_output=True)


def _repository(root: Path) -> Path:
    for path, content in FILES.items():
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content)
    _git(root, "init")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=Code Test", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture")
    return root


def _request() -> PrepareContextRequest:
    return PrepareContextRequest(
        query="fit prepare",
        include_code=True,
        assembly=ContextAssembly(sections=()),
    )


def _cited_paths(prepared: PreparedContext) -> set[str]:
    paths = set()
    for line in (prepared.content or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("{"):
            citation = json.loads(stripped)
            if isinstance(citation, dict) and "file_sha256" in citation:
                paths.add(citation["path"])
    return paths


def _code_runtime(tmp_path: Path):
    """Open a runtime whose Scope is bound to an indexed repository; yields (runtime, scoped context, root)."""

    class Fixture:
        async def __aenter__(self):
            root = _repository(tmp_path / "repository")
            database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}")
            async with open_builtin_runtime(BuiltinConfig(database=database)) as runtime:
                assert runtime.scopes is not None
                scope = await runtime.scopes.create(
                    ScopeDraft(title="Code reuse", summary="Exact code evidence", idempotency_key="code-reuse")
                )
            self.scope_id = scope.scope_id
            code = CodeConfig(
                enabled=True,
                repositories={self.scope_id: CodeRepositoryConfig(root=root)},
                cache_dir=tmp_path / "cache",
            )
            self.service = CodeService(code)
            await asyncio.to_thread(self.service.index, self.scope_id)
            self._runtime = open_builtin_runtime(
                BuiltinConfig(
                    database=database,
                    code=code,
                    inference=InferenceConfig(protection=InferenceProtectionConfig(mode="enforcing")),
                )
            )
            runtime = await self._runtime.__aenter__()
            return runtime.context.for_scope(self.scope_id), root, self

        async def __aexit__(self, *error):
            await self._runtime.__aexit__(*error)

    return Fixture()


def test_returned_code_context_survives_source_file_edit_and_removal(tmp_path):
    async def scenario():
        async with _code_runtime(tmp_path) as (scoped, root, fixture):
            prepared = await scoped.prepare(_request())
            cited = _cited_paths(prepared)
            assert "src/sample/budget.py" in cited
            assert "README.md" not in cited
            request = CheckContextBeforeSend(
                phase="before_send",
                protocol="openai-chat",
                payload=ModelJsonPayload(
                    headers={"content-type": "application/json"},
                    body=json.dumps({
                        "model": "gateway-model",
                        "messages": [{"role": "user", "content": prepared.content}],
                    }),
                ),
            )
            (root / "src/sample/budget.py").write_text(FILES["src/sample/budget.py"] + "# edited\n")
            await asyncio.to_thread(fixture.service.index, fixture.scope_id, full=True)
            assert (await scoped.check(request)).decision == "allow"
            (root / "src/sample/budget.py").unlink()
            assert (await scoped.check(request)).decision == "allow"

    asyncio.run(scenario())
