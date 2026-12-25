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

"""Supply URL-bound authorization to Codex independently of its plugin cache."""

import json
import os
import sys
import sysconfig
import tomllib
from pathlib import Path

from powercontext.cli.authorization import normalize_authorization, read_stored_authorization
from powercontext.cli.codex_binding import BINDING_ENV, binding, read_transport_policy
from powercontext.client.transport_policy import normalize_client_url
from powercontext.transport import is_plaintext_non_loopback

HELPER_NAME = "powercontext-codex-headers" + (".exe" if sys.platform == "win32" else "")
AUTH_ENV = "POWERCONTEXT_CODEX_AUTHORIZATION"
HELPER_ENV = [BINDING_ENV, "CODEX_HOME", AUTH_ENV]


def helper_path() -> Path:
    return Path(sysconfig.get_path("scripts")) / HELPER_NAME


def main() -> int:
    # Codex revokes the extra environment grant on URL overrides. Check it before reading credentials.
    marker = os.environ.get(BINDING_ENV)
    if not marker:
        return 1
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    try:
        with (home / "config.toml").open("rb") as stream:
            native = tomllib.load(stream)["mcp_servers"]["powercontext"]
        url = native["url"]
        if not isinstance(url, str) or not url.endswith("/mcp/"):
            return 1
        server_url = normalize_client_url(url.removesuffix("/mcp/"))
        if marker != binding(home, server_url):
            return 1
        if is_plaintext_non_loopback(server_url):
            saved = read_transport_policy(home / "powercontext/transport.json")
            if saved.get("server_url") != server_url or saved.get("allow_insecure_http") is not True:
                return 1
        if AUTH_ENV in os.environ:
            explicit = os.environ[AUTH_ENV]
            authorization = normalize_authorization(explicit)
            if explicit[:7].lower() != "bearer " or explicit[7:] != authorization[7:]:
                return 1
        else:
            path = home / "powercontext/credentials.json"
            authorization = read_stored_authorization(path, server_url=server_url).authorization
    except (OSError, ValueError, KeyError, TypeError):
        return 1
    print(json.dumps({"Authorization": authorization} if authorization else {}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
