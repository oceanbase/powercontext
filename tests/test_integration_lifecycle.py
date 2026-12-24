# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The integration lifecycle helpers run inside plugins that are installed without the PowerContext package.

Claude Code runs its hooks with the ``python3`` on ``PATH``, and Hermes installs no dependency for its plugin, so a
helper may import only the standard library. WorkBuddy and Hermes also ship single modules, which cannot reach their
siblings, so a module they ship may not import a sibling either.

The TypeScript helpers are bundled into, or loaded as source by, plugins that each install their own dependencies, so
a TypeScript helper may import only Node.js built-in modules. Kimi Code and ZCode run JavaScript copies of them without
a build step, so the generator removes the types, and refuses TypeScript it cannot remove.
"""

from __future__ import annotations

import ast
import io
import json
import re
import subprocess
import sys
from email.message import Message
from pathlib import Path
from time import monotonic
from types import ModuleType
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.response import addinfourl

import pytest
from generate_integration_lifecycle import COPIES, javascript

from powercontext_integration_lifecycle import scope_binding, session_start, user_prompt_submit
from powercontext_integration_lifecycle.bootstrap_state import BootstrapState
from powercontext_integration_lifecycle.diagnostics import DiagnosticThrottle
from powercontext_integration_lifecycle.host_profile import HostProfile
from powercontext_integration_lifecycle.user_prompt_submit import UserPromptEvent

ROOT = Path(__file__).parents[1]
SOURCE = ROOT / "src/powercontext_integration_lifecycle"
TYPESCRIPT_SOURCE = ROOT / "integrations/lifecycle"
# Static, side-effect, and dynamic imports, and re-exports, all name their module after `from` or `import`.
_TYPESCRIPT_SPECIFIER = re.compile(r"""\b(?:from|import)\s*\(?\s*['"]([^'"]+)['"]""")


@pytest.mark.parametrize("module", sorted(SOURCE.glob("*.py")), ids=lambda path: path.name)
def test_lifecycle_helper_imports_only_the_standard_library(module: Path) -> None:
    # Claude Code and Codex ship the whole package, so a module that only they ship may import its siblings.
    allowed = sys.stdlib_module_names if module.name in COPIES else sys.stdlib_module_names | {""}
    outside = [
        f"line {node.lineno}: {ast.unparse(node)}"
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8")))
        if isinstance(node, (ast.Import, ast.ImportFrom)) and not _top_level_names(node) <= allowed
    ]
    assert not outside, f"{module.name} imports outside the standard library: {'; '.join(outside)}"


def _top_level_names(node: ast.Import | ast.ImportFrom) -> set[str]:
    if isinstance(node, ast.Import):
        return {alias.name.partition(".")[0] for alias in node.names}
    # A relative import names a sibling, which a single-module copy cannot reach.
    return {""} if node.level else {(node.module or "").partition(".")[0]}


@pytest.mark.parametrize("module", sorted(TYPESCRIPT_SOURCE.glob("*.ts")), ids=lambda path: path.name)
def test_typescript_helper_imports_only_node_builtins(module: Path) -> None:
    outside = [
        specifier
        for specifier in _TYPESCRIPT_SPECIFIER.findall(module.read_text(encoding="utf-8"))
        if not specifier.startswith("node:")
    ]
    assert not outside, f"{module.name} imports outside the Node.js built-in modules: {', '.join(outside)}"


def test_plugin_copies_match_their_source() -> None:
    # `make check` runs the same check. Running it here as well lets the unit test jobs catch a stale copy.
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/generate_integration_lifecycle.py"), "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("typescript", "expected"),
    [
        (
            "export function scrub(text: string, authorization?: string): string {",
            "export function scrub(text, authorization) {",
        ),
        ("] as const", "]"),
    ],
)
def test_javascript_copies_drop_parameter_types_and_const_assertions(typescript: str, expected: str) -> None:
    assert javascript(TYPESCRIPT_SOURCE / "prompt-privacy.ts", f"{typescript}\n") == f"{expected}\n"


@pytest.mark.parametrize(
    "typescript",
    [
        "export function scrub(text: string = ''): string {",
        "export function first<T>(items: T[]): T {",
        "export function scrub(options: { limit: number, text: string }): string {",
        "  return wrap<Error>(value)",
        "  return wrap<Promise<Error>>(value)",
        "export type Verdict = 'allow' | 'block'",
        "const limit: number = 3",
        "const verdict = value as Verdict",
        "const scrub = (text: string) => text",
        "export function scrub(this: void, text: string): string {\n  return text\n}",
        "export function scrub(this: Map<string, number>, text: string) {",
        "export function scrub(\n  this: void,\n  text: string,\n): string {",
        "class Scrubber {\n  scrub(this: Scrubber, text: string): string {",
        "class Scrubber {\n  scrub(\n    this: Scrubber,\n    text: string,\n  ) {",
        "class Scrubber {\n  scrub(text?: string) {",
        "const scrubber = {\n  scrub(text: string) {",
        "try {\n  scrub()\n} catch (error: unknown) {",
        "const scrub = (\n  text: string,\n) => text",
        "const scrub = flag\n  ? (text): string => text\n  : other",
        "const scrub = (text?) => text",
        "const scrub = (\n  limit?,\n  text: string,\n) => text",
        "const { limit }: Options = options",
        "  const size = Buffer.byteLength(characters[start - 1]!, 'utf8')",
        "  return scrub(text)!.trim()",
        "  return limit!",
    ],
)
def test_javascript_copies_refuse_typescript_they_cannot_drop(typescript: str) -> None:
    # Each would otherwise lose code, change its meaning, or leave the copy unloadable.
    with pytest.raises(SystemExit, match="cannot drop"):
        javascript(TYPESCRIPT_SOURCE / "prompt-privacy.ts", f"{typescript}\n")


@pytest.mark.parametrize(
    "javascript_source",
    [
        "scrub(this)",
        "const limit = this.limit",
        "const note = 'scrub(this: void)' // scrub(this: void)",
        "const pattern = /scrub\\(this: void\\)/u",
        "const pick = choose(flag ? this : other)",
        "const options = scrub({ limit: 3, [key]: [flag ? 1 : 2] })",
        "const limit = options?.limit ? options.limit : (fallback ?? 3)",
        "const limit = flag\n  ? (first)\n  : second",
        "switch (kind) {\n  case 'text':\n    break\n  default:\n    break\n}",
        "switch (true) {\n  case text.startsWith('key'):\n    break\n  case (flag ? 1 : 2):\n    break\n}",
        "const limit = flag ? (first) : second",
        "outer: for (const item of items) {\n  break outer\n}",
        "const changed = limit!==other && (first)!=second && !flag && ![value].includes(other)",
    ],
)
def test_javascript_copies_keep_colons_and_negations_that_javascript_allows(javascript_source: str) -> None:
    source = f"{javascript_source}\n"
    assert javascript(TYPESCRIPT_SOURCE / "prompt-privacy.ts", source) == source


@pytest.mark.parametrize(
    "typescript",
    [
        "const note = `first line\n] as const\n`",
        "const note = `${`\n] as const\n`}`",
        "const note = '`' + `\n] as const\n` + '`'",
        "const note = /[`]/.source + `\n] as const\n`",
        "const note = 1 /* ` */ + `\n] as const\n`",
        "const count = 2\n* `\n] as const\n*`.length",
        "const note = 'first line \\\n] as const'",
        "const half = (total) / 2",
        'let of = 4\nconst half = of / 2; const note = "/ ] as const"; // "',
        "const café = 1",
        "const x² = 1",
        'const half = this.#return / 2; const note = "/ ] as const"; // "',
        'const half = x\u200dreturn / 2; const note = "/ ] as const"; // "',
        'const half = x\\u{41}return / 2; const note = "/ ] as const"; // "',
    ],
)
def test_javascript_copies_refuse_literals_they_cannot_follow(typescript: str) -> None:
    # The conversion rewrites code only, so it must know where every literal ends; it would otherwise drop ` as const`
    # from a literal's runtime value.
    with pytest.raises(SystemExit, match="cannot convert"):
        javascript(TYPESCRIPT_SOURCE / "prompt-privacy.ts", f"{typescript}\n")


@pytest.mark.parametrize(
    "typescript",
    [
        "/*\n] as const\n*/",
        "const pattern = /] as const/u",
        "const note = '] as const' // ] as const",
        "export function scrub(text: string) { // (text: string): string {",
        'const half = limits.return / 2; const note = "/ ] as const"; // "',
        'export default /\'/; const note = "\' ] as const"; // "',
        '// note\f/*\nconst note = "*/ ] as const"; // "',
        '#!/usr/bin/env node /*\nconst note = "*/ ] as const"; // "',
        'const kinds = [...typeof /\'/]; const note = "\' ] as const"; // "',
        'const inside = 1. in /\'/; const note = "\' ] as const"; // "',
        'const half = limits?.return / 2; const note = "/ ] as const"; // "',
    ],
)
def test_javascript_copies_leave_comments_and_literals_unchanged(typescript: str) -> None:
    converted = javascript(TYPESCRIPT_SOURCE / "prompt-privacy.ts", f"{typescript}\n")
    assert converted.count("] as const") == typescript.count("] as const")
    assert converted.count("(text: string): string {") == typescript.count("(text: string): string {")


@pytest.fixture
def hook_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HostProfile:
    monkeypatch.setenv("POWERCONTEXT_DIAGNOSTIC_STATE_FILE", str(tmp_path / "diagnostics.json"))
    monkeypatch.setenv("POWERCONTEXT_BOOTSTRAP_STATE_DIR", str(tmp_path))
    return HostProfile(
        integration="codex",
        user_agent="test",
        component="test",
        prompt_id_field="turn_id",
        diagnostics=DiagnosticThrottle("diagnostics.json"),
        bootstrap_state=BootstrapState("POWERCONTEXT_BOOTSTRAP_STATE_DIR", "PLUGIN_DATA"),
    )


def _fail_response_decoding(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, status: int, error: type[Exception]
) -> Mock:
    # Model deeply nested JSON and overlong integers without exhausting the test worker's stack or relying on its
    # integer digit limit. Only the client under test sees the failing decoder.
    decoder = Mock(wraps=json)
    decoder.loads.side_effect = error
    monkeypatch.setattr(module, "json", decoder)
    body = io.BytesIO(b"{}")
    if status == 200:
        response = Mock(return_value=addinfourl(body, Message(), "http://localhost", status))
    else:
        response = Mock(side_effect=HTTPError("http://localhost", status, "error", Message(), body))
    monkeypatch.setattr(module, "open_bounded", response)
    # An empty object could also fail schema validation. Check that the decoder fault was reached.
    return decoder.loads


@pytest.mark.parametrize(
    ("module", "status", "outcome"),
    [
        pytest.param(scope_binding, 404, "version_mismatch", id="resolution-error"),
        pytest.param(scope_binding, 200, "invalid_response", id="resolution"),
        pytest.param(session_start, 200, "invalid_response", id="bootstrap"),
    ],
)
@pytest.mark.parametrize("error", [RecursionError, ValueError])
def test_session_start_reports_decoder_limits(
    hook_host: HostProfile,
    module: ModuleType,
    status: int,
    outcome: str,
    error: type[Exception],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failing_decode = _fail_response_decoding(monkeypatch, module, status, error)
    hook_host.bootstrap_state.save_receipt("session", "scope:test", "bcr_previous")

    def resolve(deadline: float) -> str:
        if module is session_start:
            return "scope:test"
        settings = scope_binding.ScopeBindingSettings("http://localhost", None, None, 5)
        return scope_binding.resolve_scope_id(
            hook_host, str(tmp_path), session_id="session", settings=settings, deadline=deadline
        )

    connection = session_start.BootstrapConnection(
        server_url="http://localhost",
        authorization=None,
        request_timeout_seconds=5,
        http_budget_seconds=5,
        enabled=True,
        max_bytes=8192,
        handoff=None,
        resolve_scope_id=resolve,
        read_error_code=scope_binding.read_error_code,
    )
    event = session_start.SessionStartEvent("session", str(tmp_path), "compact", None)
    session_start.run_session_start(hook_host, event, connect=lambda: connection, emit=pytest.fail)
    assert failing_decode.called
    assert json.loads(capsys.readouterr().err)["outcome"] == outcome
    assert hook_host.bootstrap_state.load_receipt_state("session") is None


@pytest.mark.parametrize("status", [200, 422])
@pytest.mark.parametrize("error", [RecursionError, ValueError])
def test_prompt_reports_decoder_limits(
    hook_host: HostProfile, status: int, error: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_decode = _fail_response_decoding(monkeypatch, user_prompt_submit, status, error)
    monkeypatch.setattr(user_prompt_submit, "resolve_scope_id", lambda *args, **kwargs: "scope:test")
    settings = user_prompt_submit.PromptSettings(
        scope_binding=scope_binding.ScopeBindingSettings("http://localhost", None, None, 5),
        include_code=False,
        context_assembly=None,
        prompt_recall=True,
        capture_prompts=False,
        flush_on_capture=False,
        flush_max_calls=0,
    )
    event = UserPromptEvent("Recall context", "/workspace", None, None)
    result = user_prompt_submit.run_user_prompt_submit(hook_host, event, settings, deadline=monotonic() + 5)
    assert failing_decode.called
    assert result is not None and result.context is None
    (diagnostic,) = result.diagnostics
    assert diagnostic["outcome"] == "invalid_response"
    assert diagnostic.get("http_status") == (422 if status == 422 else None)


def test_prompt_event_repr_leaves_out_the_prompt_and_the_working_directory() -> None:
    event = UserPromptEvent(
        prompt="Remember the synthetic launch phrase.",
        cwd="/workspace/synthetic-private-project",
        session_id="session-1",
        prompt_id="prompt-1",
    )

    assert "synthetic launch phrase" not in repr(event)
    assert "synthetic-private-project" not in repr(event)
