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

import argparse
import json
import os
import tomllib
from pathlib import Path

from powercontext.cli.authorization import read_stored_authorization
from powercontext.client.transport_policy import normalize_client_url, resolve_client_transport
from powercontext.transport import is_plaintext_non_loopback


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-config", type=Path, required=True)
    parser.add_argument("--server-url", required=True)
    parser.add_argument("--client-config", type=Path)
    args = parser.parse_args()
    try:
        server_url = normalize_client_url(args.server_url)
        with args.codex_config.open("rb") as stream:
            native = tomllib.load(stream)["mcp_servers"]["powercontext"]
        # A running Codex session may still invoke the command for the previous endpoint.
        if native["url"] != f"{server_url}/mcp/":
            return 1
        if is_plaintext_non_loopback(server_url):
            if args.client_config is not None:
                os.environ["POWERCONTEXT_CLIENT_CONFIG_FILE"] = str(args.client_config)
            _, allowed = resolve_client_transport("codex", server_url=server_url)
            if not allowed:
                return 1
        path = args.codex_config.parent / "powercontext" / "credentials.json"
        authorization = read_stored_authorization(path, server_url=server_url).authorization
    except (OSError, ValueError, KeyError, TypeError):
        return 1
    print(json.dumps({"Authorization": authorization} if authorization else {}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
