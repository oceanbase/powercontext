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

"""Optional LibreOffice renderer for actual DOCX page counts."""

from __future__ import annotations

import hashlib
import math
import os
import platform
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from importlib.metadata import version
from inspect import getsource
from pathlib import Path
from xml.sax.saxutils import escape

from pc_knowledge_base.parser_contract import ContentError

RENDERER_ERROR = "Unable to verify pages via the configured renderer"


class LibreOfficeRenderer:
    def __init__(
        self,
        executable: str | Path,
        expected_version: str,
        fonts: dict[str, str],
        *,
        platform_identity: str | None = None,
        timeout_seconds: float = 180,
        max_output_bytes: int = 256_000_000,
        max_memory_bytes: int = 4_000_000_000,
    ) -> None:
        if not expected_version or not fonts or timeout_seconds <= 0 or max_output_bytes <= 0 or max_memory_bytes <= 0:
            raise ValueError("Renderer version, fonts and positive resource limits are required")  # noqa: TRY003
        if len({Path(path).name for path in fonts}) != len(fonts):
            raise ValueError("Renderer font names must be unique")  # noqa: TRY003
        self.executable = Path(executable)
        self.expected_version = expected_version
        self.fonts = dict(fonts)
        self.platform_identity = platform_identity or f"{sys.platform}-{platform.machine()}"
        self.timeout_seconds = timeout_seconds
        self.max_output_bytes = max_output_bytes
        self.max_memory_bytes = max_memory_bytes

    def identity(self) -> dict[str, object]:
        named_fonts = {Path(path).name: digest for path, digest in self.fonts.items()}
        return {
            "adapter_sha256": hashlib.sha256(getsource(LibreOfficeRenderer).encode()).hexdigest(),
            "renderer": "libreoffice",
            "version": self.expected_version,
            "platform": self.platform_identity,
            "fonts": named_fonts,
            "pdf_parser": "pypdfium2",
            "pdf_parser_version": version("pypdfium2"),
        }

    def _base_environment(self) -> dict[str, str]:
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        for name in ("LANG", "LC_ALL", "LD_LIBRARY_PATH"):
            if value := os.environ.get(name):
                environment[name] = value
        environment.setdefault("LANG", "C.UTF-8")
        environment.setdefault("LC_ALL", environment["LANG"])
        return environment

    def _check_environment(self) -> None:
        if not self.executable.is_absolute() or not self.executable.is_file():
            raise ContentError(RENDERER_ERROR)
        try:
            result = subprocess.run(  # noqa: S603 - the configured absolute renderer receives only --version.
                [str(self.executable), "--version"],
                capture_output=True,
                check=False,
                timeout=10,
                env=self._base_environment(),
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ContentError(RENDERER_ERROR) from error
        match = re.search(r"\bLibreOffice\s+(\S+)", result.stdout.decode("utf-8", errors="replace"))
        if result.returncode != 0 or match is None or match.group(1) != self.expected_version:
            raise ContentError(RENDERER_ERROR)
        for name, expected_digest in self.fonts.items():
            try:
                digest = hashlib.sha256(Path(name).read_bytes()).hexdigest()
            except OSError as error:
                raise ContentError(RENDERER_ERROR) from error
            if digest != expected_digest:
                raise ContentError(RENDERER_ERROR)

    def _set_process_limits(self) -> None:
        cpu_seconds = max(1, math.ceil(self.timeout_seconds))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (self.max_memory_bytes, self.max_memory_bytes))
        resource.setrlimit(resource.RLIMIT_FSIZE, (self.max_output_bytes, self.max_output_bytes))

    def _prepare_profile(self, profile: Path) -> None:
        user = profile / "user"
        user.mkdir()
        (user / "registrymodifications.xcu").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>'
            '<item oor:path="/org.openoffice.Office.Writer/Content">'
            '<prop oor:name="UpdateLink" oor:op="fuse"><value>0</value></prop></item></oor:items>',
            encoding="utf-8",
        )

    def _prepare_fonts(self, root: Path) -> Path:
        directory = root / "fonts"
        cache = root / "font-cache"
        directory.mkdir()
        cache.mkdir()
        for name in self.fonts:
            shutil.copyfile(name, directory / Path(name).name)
        config = root / "fonts.conf"
        config.write_text(
            f'<?xml version="1.0"?><fontconfig><dir>{escape(str(directory))}</dir>'
            f"<cachedir>{escape(str(cache))}</cachedir></fontconfig>",
            encoding="utf-8",
        )
        return config

    def count_pages(self, data: bytes) -> int:
        self._check_environment()
        try:
            with tempfile.TemporaryDirectory(prefix="pc-docx-renderer-") as temporary:
                root = Path(temporary)
                source = root / "source.docx"
                profile = root / "profile"
                output = root / "output"
                profile.mkdir()
                output.mkdir()
                source.write_bytes(data)
                self._prepare_profile(profile)
                font_config = self._prepare_fonts(root)
                environment = self._base_environment()
                environment.update(
                    HOME=str(root),
                    TMPDIR=str(root),
                    XDG_CONFIG_HOME=str(profile),
                    SAL_USE_VCLPLUGIN="svp",
                    SAL_DISABLE_OPENCL="1",
                    FONTCONFIG_FILE=str(font_config),
                )
                command = [
                    str(self.executable),
                    "--headless",
                    "--nologo",
                    "--nodefault",
                    "--nofirststartwizard",
                    "--norestore",
                    "--nolockcheck",
                    f"-env:UserInstallation={profile.as_uri()}",
                    "--convert-to",
                    "pdf:writer_pdf_Export",
                    "--outdir",
                    str(output),
                    str(source),
                ]
                process = subprocess.Popen(  # noqa: S603 - arguments are fixed and paths are renderer-owned.
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=environment,
                    start_new_session=True,
                    preexec_fn=self._set_process_limits,
                )
                try:
                    process.communicate(timeout=self.timeout_seconds)
                except subprocess.TimeoutExpired as error:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()
                    raise ContentError(RENDERER_ERROR) from error
                return self._rendered_page_count(output / "source.pdf", process.returncode)
        except ContentError:
            raise
        except (OSError, subprocess.SubprocessError) as error:
            raise ContentError(RENDERER_ERROR) from error

    def _rendered_page_count(self, rendered: Path, returncode: int) -> int:
        if returncode != 0 or not rendered.is_file() or rendered.stat().st_size > self.max_output_bytes:
            raise ContentError(RENDERER_ERROR)
        try:
            import pypdfium2

            document = pypdfium2.PdfDocument(str(rendered))
            try:
                pages = len(document)
            finally:
                document.close()
        except Exception as error:
            raise ContentError(RENDERER_ERROR) from error
        if pages <= 0:
            raise ContentError(RENDERER_ERROR)
        return pages
