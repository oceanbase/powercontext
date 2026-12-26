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

"""Bind the Codex header helper's environment grant to one home and endpoint."""

import codecs
import hashlib
import json
import re
import stat
from pathlib import Path

from powercontext.cli.installation import SetupError
from powercontext.client.transport_policy import normalize_client_url

BINDING_ENV = "POWERCONTEXT_MCP_BINDING"
POLICY_HEADER = {"managed_by": "powercontext setup codex", "version": 1}
_PREFIX = b"# Managed by powercontext setup codex"
_KEY = BINDING_ENV.encode()
_OWNED = re.compile(rb"\A" + _PREFIX + rb"\r?\n" + _KEY + rb"=[0-9a-f]{64}(?:\r?\n|\Z)")
_ASSIGNMENT = re.compile(rb"^[ \t]*(?:export[ \t]+)?" + _KEY + rb"[ \t]*=", re.MULTILINE | re.IGNORECASE)


def read_transport_policy(path: Path) -> dict[str, object]:
    """Only setup's own policy may authorize HTTP or be replaced on reconfiguration."""
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return {}
    try:
        saved = json.loads(path.read_bytes())
    except (ValueError, OSError):
        return {}
    if (
        isinstance(saved, dict)
        and saved.keys() == {*POLICY_HEADER, "server_url", "allow_insecure_http"}
        and type(saved["version"]) is int
        and POLICY_HEADER.items() <= saved.items()
        and isinstance(saved["server_url"], str)
        and isinstance(saved["allow_insecure_http"], bool)
    ):
        return saved
    return {}


def binding(home: Path, server_url: str) -> str:
    """Produce a nonsecret marker for the endpoint selected at Codex startup."""
    return hashlib.sha256(f"{home.resolve()}\0{normalize_client_url(server_url)}".encode()).hexdigest()


def binding_updates(home: Path, server_url: str | None) -> dict[Path, bytes]:
    """Prepend a managed block so even an unterminated last line stays untouched."""
    path = home / ".env"
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise SetupError(f"Expected a regular Codex environment file at {path}")  # noqa: TRY003
        original = path.read_bytes()
    except FileNotFoundError:
        original = b""
    except OSError:
        raise SetupError(f"Cannot read the Codex environment file at {path}") from None  # noqa: TRY003

    bom = codecs.BOM_UTF8 if original.startswith(codecs.BOM_UTF8) else b""
    rest = _OWNED.sub(b"", original[len(bom) :], count=1)
    if _ASSIGNMENT.search(rest):
        raise SetupError(f"Conflicting {BINDING_ENV} assignment in {path}. Review it before retrying.")  # noqa: TRY003
    block = b""
    if server_url is not None:
        newline = b"\r\n" if b"\r\n" in original else b"\n"
        block = newline.join((_PREFIX, _KEY + b"=" + binding(home, server_url).encode(), b""))
    updated = bom + block + rest
    return {} if updated == original else {path: updated}
