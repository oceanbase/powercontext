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

"""Entry point for the disposable real Core used by Gateway process fixtures."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> None:
    source, workspace, port, target = sys.argv[1:]
    source_path = Path(source).resolve()
    if not (source_path / "src/powercontext").is_dir():
        raise SystemExit(f"Core source tree is missing src/powercontext: {source_path}")  # noqa: TRY003
    sys.path.insert(0, str(source_path / "src"))

    import uvicorn
    from pydantic import SecretStr

    from powercontext.builtin.inference.privacy import InferenceProtectionConfig, UpstreamProfile
    from powercontext.builtin.persistence.sqlite import SQLiteConfig
    from powercontext.builtin.runtime.config import InferenceConfig
    from powercontext.server.factory import create_server_app
    from powercontext.server.settings import (
        AccessControlConfig,
        BearerAuthConfig,
        DashboardConfig,
        McpConfig,
        ServerSettings,
    )

    settings = ServerSettings(
        workspace=Path(workspace),
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{workspace}/core.db"),
        mcp=McpConfig(enabled=False),
        dashboard=DashboardConfig(enabled=False),
        access=AccessControlConfig(mode="enforced", deployment_id="gateway-process-fixture"),
        auth=BearerAuthConfig(enabled=True, token=SecretStr(os.environ["PC_G8A_CORE_TOKEN"])),
        inference=InferenceConfig(
            protection=InferenceProtectionConfig(
                mode="enforcing",
                forbidden_values=(SecretStr("synthetic-forbidden-value"),),
                targets={
                    "bench": UpstreamProfile(
                        endpoint=target,
                        model="bench-model",
                        protocol="openai-chat",
                        context_window_tokens=1_048_576,
                        max_output_tokens=65_536,
                        validated_utf8_token_bound=True,
                    )
                },
            )
        ),
    )
    print(json.dumps({"event": "core_starting", "port": int(port)}), flush=True)
    app = create_server_app(settings=settings)

    @app.get("/__benchmark/asyncio-debug")
    async def benchmark_asyncio_debug() -> dict[str, bool]:
        import asyncio

        return {"debug": asyncio.get_running_loop().get_debug()}

    @app.middleware("http")
    async def observe_context_checks(request, call_next):
        response = await call_next(request)
        if request.method == "POST" and request.url.path == "/v1/context/check":
            print(json.dumps({"event": "core_context_check", "status": response.status_code}), flush=True)
        return response

    uvicorn.run(app, host="127.0.0.1", port=int(port), access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
