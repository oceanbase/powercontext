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

"""Supply saved authorization to Codex's native HTTP MCP client over its private pipe."""

from __future__ import annotations

import argparse
import json
import os
import tomllib
from pathlib import Path

from powercontext_lifecycle.client_config import load_client_settings, normalize_server_url
from settings import _server_url_from_mcp_configuration, _stored_authorization


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", type=Path, required=True)
    parser.add_argument("--client-config", type=Path)
    parser.add_argument("--codex-config", type=Path)
    parser.add_argument("--server-url")
    args = parser.parse_args()
    try:
        if args.client_config is None and args.codex_config is None and args.server_url is None:
            # Older setup commands are bound to the URL in the plugin's own MCP declaration.
            server_url = _server_url_from_mcp_configuration()
        else:
            if args.client_config is None or args.codex_config is None:
                return 1
            os.environ["POWERCONTEXT_CLIENT_CONFIG_FILE"] = str(args.client_config)
            saved = load_client_settings("codex")
            server_url = normalize_server_url(
                saved["server_url"], allow_insecure_http=saved.get("allow_insecure_http", False)
            )
            with args.codex_config.open("rb") as stream:
                native = tomllib.load(stream)["mcp_servers"]["powercontext"]
            # A running Codex session can retain the old helper command after setup changes both files.
            if server_url != args.server_url or native["url"] != f"{server_url}/mcp/":
                return 1
        authorization = _stored_authorization(server_url, credential_file=args.credential_file)
    except (OSError, ValueError, KeyError, TypeError):
        return 1
    print(json.dumps({"Authorization": authorization} if authorization else {}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
