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

"""Plugin declarations and module loading shared by the Server check and Workers.

A plugin is a directory named after the plugin that contains ``plugin.py``. Importing
it must assign an ``ArtifactPlugin`` to ``plugin``. The Server imports user code only
in a child process; the declaration crosses process boundaries as ``PluginManifest``.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import json
import re
import sys
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from powercontext.plugins import ArtifactPlugin, ArtifactPluginSpec, PluginSpec, SourcePlugin, SourcePluginSpec

CHECK_TIMEOUT_SECONDS = 60
ENTRY_FILE = "plugin.py"
IGNORE_FILE = ".pluginignore"
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
# MCP clients commonly reject longer tool names.
MCP_TOOL_NAME_LIMIT = 64


class PluginConfigError(ValueError):
    """A plugin directory or its declaration cannot be loaded."""


class PluginManifest(BaseModel):
    """The picklable, code-free declaration of one loaded plugin."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=_NAME.pattern)
    spec: Annotated[ArtifactPluginSpec | SourcePluginSpec, Field(discriminator="kind")]
    # Content digest of the plugin directory when it was checked; see ``code_fingerprint``.
    fingerprint: str = ""
    # Declarative manifests of the Source Definitions the plugin submits through its routes.
    source_manifests: tuple[dict[str, JsonValue], ...] = ()
    # Digest of everything above except the fingerprint: whether a new version changes what core registers.
    declaration_digest: str = ""
    upgrade: bool = False

    @property
    def binding_name(self) -> str:
        return f"plugin:{self.name}"

    @property
    def artifact(self) -> ArtifactPluginSpec | None:
        return self.spec if isinstance(self.spec, ArtifactPluginSpec) else None

    @property
    def source(self) -> SourcePluginSpec | None:
        return self.spec if isinstance(self.spec, SourcePluginSpec) else None


def mcp_tool_name(plugin: str, handler: str) -> str:
    # Plugin names have no underscores, so the first double underscore always ends the plugin name.
    return f"{plugin}__{handler}"


def _ignore_file_lines(root: Path) -> list[str]:
    path = root / IGNORE_FILE
    if not path.is_symlink() and not path.exists():
        return []
    if path.is_symlink():
        # The same limits as any link in a version, checked before the link's content is read.
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise PluginConfigError(f"{IGNORE_FILE} is a link that cannot be resolved") from None  # noqa: TRY003
        if not target.is_relative_to(root):
            raise PluginConfigError(f"{IGNORE_FILE} links outside the plugin directory")  # noqa: TRY003
    if not path.is_file():
        raise PluginConfigError(f"{IGNORE_FILE} is not a file")  # noqa: TRY003
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise PluginConfigError(f"{IGNORE_FILE} cannot be read as UTF-8 text") from None  # noqa: TRY003


def ignored_entries(root: Path) -> frozenset[str]:
    """The top-level names a plugin's ``.pluginignore`` keeps out of its versions.

    One name per line; blank lines and lines starting with ``#`` are skipped, and a trailing slash
    is allowed. A name is a single entry of the plugin directory, not a path or a pattern, so what
    a version leaves out can be read off the file. A name that matches nothing is allowed: a
    deployer may install the plugin without its development files.
    """

    names: set[str] = set()
    for number, line in enumerate(_ignore_file_lines(root), start=1):
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        name = name.removesuffix("/")
        if not name or name in {".", ".."} or any(character in name for character in "/\\*?["):
            raise PluginConfigError(f"{IGNORE_FILE} line {number} is not the name of a top-level entry")  # noqa: TRY003
        if name in {ENTRY_FILE, IGNORE_FILE}:
            raise PluginConfigError(f"{IGNORE_FILE} line {number} cannot ignore {name}")  # noqa: TRY003
        if name in names:
            raise PluginConfigError(f"{IGNORE_FILE} line {number} repeats an entry")  # noqa: TRY003
        names.add(name)
    return frozenset(names)


def version_files(directory: Path) -> list[tuple[PurePosixPath, Path]]:
    """Every file of a plugin version, by relative path, with the file that holds its content.

    Symbolic links count as the files and directories they lead to, so a version copied from this
    list holds no links. Links must stay inside the plugin directory: a version never includes
    files from elsewhere, which plugin pages could otherwise serve.

    Top-level entries named in ``.pluginignore`` are left out without being read, so development
    files next to the plugin neither change its fingerprint nor reach its snapshot. The file itself
    is part of the version: changing what is ignored is a new version.
    """

    root = directory.resolve()
    ignored = ignored_entries(root)
    files: list[tuple[PurePosixPath, Path]] = []

    def walk(real: Path, relative: PurePosixPath, ancestors: frozenset[Path]) -> None:
        for entry in sorted(real.iterdir(), key=lambda item: item.name):
            if entry.name == "__pycache__" or (real == root and entry.name in ignored):
                continue
            try:
                target = entry.resolve(strict=entry.is_symlink())
            except (OSError, RuntimeError):
                # A dangling link or a loop of links; Python versions report loops differently.
                raise PluginConfigError(f"{relative / entry.name} is a link that cannot be resolved") from None  # noqa: TRY003
            if entry.is_symlink() and not target.is_relative_to(root):
                raise PluginConfigError(f"{relative / entry.name} links outside the plugin directory")  # noqa: TRY003
            if target.is_dir():
                if target in ancestors:
                    raise PluginConfigError(f"{relative / entry.name} links to a directory that contains it")  # noqa: TRY003
                walk(target, relative / entry.name, ancestors | {target})
            elif target.is_file():
                files.append((relative / entry.name, target))

    walk(root, PurePosixPath(), frozenset({root}))
    return files


def code_fingerprint(directory: Path) -> str:
    """SHA-256 over relative paths and contents, so any content change shows, whatever the timestamps."""

    digest = hashlib.sha256()
    for relative, path in version_files(directory):
        digest.update(str(relative).encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def load_module(directory: Path, name: str) -> ModuleType:
    root = directory.resolve()
    path = root / ENTRY_FILE
    if not path.is_file():
        raise PluginConfigError(f"the plugin directory has no {ENTRY_FILE}")  # noqa: TRY003
    # Read before any plugin code runs, as a Server scan does: an invalid ignore file fails the load by itself.
    ignored = ignored_entries(root)
    module_name = f"powercontext_plugin_{name.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise PluginConfigError("plugin entry is unavailable")  # noqa: TRY003
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    # Plugins may import sibling modules from their own directory.
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    before = set(sys.modules)
    spec.loader.exec_module(module)
    # A version snapshot holds no ignored entries, so importing from one fails there. A directory loaded as it is,
    # as on a device, still has them on disk; refusing the import here keeps the two from disagreeing. Only what
    # this import brought in counts: tests kept in an ignored directory are already imported when they load the plugin.
    imported = [loaded for key, loaded in list(sys.modules.items()) if key not in before]
    for entry in sorted(ignored):
        if any(_is_inside(loaded, root / entry) for loaded in imported):
            raise PluginConfigError(f"{ENTRY_FILE} imports from {entry}, which {IGNORE_FILE} ignores")  # noqa: TRY003
    return module


def _is_inside(module: ModuleType, location: Path) -> bool:
    # A package without ``__init__.py`` has no file, only the directories it spans.
    origins = [getattr(module, "__file__", None), *getattr(module, "__path__", ())]
    return any(isinstance(origin, str) and Path(origin).is_relative_to(location) for origin in origins)


def load_plugin(directory: Path, name: str | None = None) -> tuple[PluginManifest, ArtifactPlugin | SourcePlugin]:
    """Import ``plugin.py`` and validate its declaration without calling the factory.

    ``name`` defaults to the directory name; a version snapshot passes the plugin's name.
    """

    name = directory.name if name is None else name
    if _NAME.fullmatch(name) is None:
        raise PluginConfigError("the directory name is not a valid plugin name")  # noqa: TRY003
    declaration = getattr(load_module(directory, name), "plugin", None)
    if not isinstance(declaration, ArtifactPlugin | SourcePlugin):
        raise PluginConfigError(f"{ENTRY_FILE} must assign an ArtifactPlugin or a SourcePlugin to plugin")  # noqa: TRY003
    for function in (declaration.setup, declaration.upgrade):
        if function is not None and not inspect.iscoroutinefunction(function):
            raise PluginConfigError("setup and upgrade must be async functions")  # noqa: TRY003
    model: type[PluginSpec] = ArtifactPluginSpec if isinstance(declaration, ArtifactPlugin) else SourcePluginSpec
    try:
        spec = model.model_validate(declaration.model_dump(mode="json"))
    except ValidationError as error:
        fields = ", ".join(".".join(str(part) for part in item["loc"]) or "plugin" for item in error.errors())
        raise PluginConfigError(f"invalid declaration fields: {fields}") from error  # noqa: TRY003
    _check_routes_and_pages(directory, name, spec)
    from powercontext.sources.observations import manifest_for_definition

    try:
        source_manifests = tuple(
            manifest_for_definition(definition).model_dump(mode="json", by_alias=True)
            for definition in declaration.definitions
        )
    except Exception as error:
        raise PluginConfigError("invalid Source Definitions") from error  # noqa: TRY003
    declared = {
        "name": name,
        "spec": spec.model_dump(mode="json"),
        "source_manifests": source_manifests,
        "upgrade": declaration.upgrade is not None,
    }
    return (
        PluginManifest(
            name=name,
            spec=spec,
            fingerprint=code_fingerprint(directory),
            source_manifests=source_manifests,
            declaration_digest=hashlib.sha256(json.dumps(declared, sort_keys=True).encode()).hexdigest(),
            upgrade=declaration.upgrade is not None,
        ),
        declaration,
    )


async def check_plugin_directory(directory: Path, name: str | None = None) -> PluginManifest:
    """Import user code only in a time-limited child process."""

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "powercontext.builtin.plugins.manifest",
        str(directory),
        *(() if name is None else (name,)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), CHECK_TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise ValueError("plugin check timed out") from None  # noqa: TRY003
    lines = output.decode("utf-8", "replace").strip().splitlines()
    try:
        result = json.loads(lines[-1])
    except (IndexError, ValueError):
        raise ValueError("plugin check produced no result") from None  # noqa: TRY003
    if "error" in result:
        raise ValueError(result["error"])
    return PluginManifest.model_validate(result["manifest"])


def _check_routes_and_pages(directory: Path, name: str, spec: PluginSpec) -> None:
    tools: set[str] = set()
    for route in () if spec.api is None else spec.api.routes:
        if not route.mcp:
            continue
        tool = mcp_tool_name(name, route.handler)
        if len(tool) > MCP_TOOL_NAME_LIMIT:
            raise PluginConfigError(f"MCP tool names are at most {MCP_TOOL_NAME_LIMIT} characters")  # noqa: TRY003
        if tool in tools:
            # A tool is named after its handler, so a second route would never be reachable through MCP.
            raise PluginConfigError("MCP routes need distinct handlers; each handler is one tool")  # noqa: TRY003
        tools.add(tool)
        if {"query", "body"} & set(re.findall(r"{([A-Za-z_][A-Za-z0-9_]*)}", route.path)):
            # A tool's arguments are its path parameters next to `query` and `body`.
            raise PluginConfigError("MCP routes cannot name a path parameter query or body")  # noqa: TRY003
    if spec.pages is not None:
        # Pages are served from the version snapshot, which holds no ignored entries. The entry file is part of
        # the path because pages.directory may be the plugin directory itself.
        if (PurePosixPath(spec.pages.directory) / spec.pages.entry).parts[0] in ignored_entries(directory.resolve()):
            raise PluginConfigError(f"pages are under an entry that {IGNORE_FILE} ignores")  # noqa: TRY003
        pages = (directory.resolve() / spec.pages.directory).resolve()
        if not pages.is_relative_to(directory.resolve()) or not (pages / spec.pages.entry).is_file():
            raise PluginConfigError("pages.entry must be a file inside pages.directory")  # noqa: TRY003


def main() -> None:
    """Check one plugin directory in a child process and report the outcome as JSON."""

    try:
        manifest, _ = load_plugin(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else None)
    except Exception as error:
        message = (
            str(error)
            if isinstance(error, PluginConfigError)
            else f"import or validation failed: {type(error).__name__}"
        )
        print(json.dumps({"error": message}))
        return
    print(json.dumps({"manifest": manifest.model_dump(mode="json")}))


if __name__ == "__main__":
    main()
