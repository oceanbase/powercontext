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


def _observe_audit_batches():
    """Measure SQLite audit batches on the disposable Core, including driver scheduling."""
    from contextvars import ContextVar
    from time import perf_counter_ns

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    # Runtime checks flush in a child task. Share only timing data with its HTTP parent.
    current: ContextVar[list[list[int]] | None] = ContextVar("audit_batches", default=None)

    @event.listens_for(Engine, "before_cursor_execute")
    def start(connection, _cursor, _statement, _parameters, context, executemany):
        batches = current.get()
        if (
            batches is not None
            and executemany
            and context.isinsert
            and context.compiled.statement.table.name == "pc_access_audit"
        ):
            sample = [perf_counter_ns()]
            batches.append(sample)
            connection.info["benchmark_audit_batch"] = sample

    @event.listens_for(Engine, "after_cursor_execute")
    def finish(connection, _cursor, _statement, _parameters, _context, _executemany):
        sample = connection.info.get("benchmark_audit_batch")
        if sample is not None and len(sample) == 1:
            sample.append(perf_counter_ns())

    @event.listens_for(Engine, "commit")
    def commit(connection):
        sample = connection.info.get("benchmark_audit_batch")
        if sample is not None:
            sample.append(perf_counter_ns())

    @event.listens_for(Engine, "checkin")
    def checkin(_driver, record):
        sample = record.info.pop("benchmark_audit_batch", None)
        if sample is not None:
            sample.append(perf_counter_ns())

    @event.listens_for(Engine, "rollback")
    def rollback(connection):
        connection.info.pop("benchmark_audit_batch", None)

    return current


def main() -> None:
    source, workspace, port, target, *options = sys.argv[1:]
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
    timing = _observe_audit_batches() if "--audit-timing" in options else None

    @app.get("/__benchmark/asyncio-debug")
    async def benchmark_asyncio_debug() -> dict[str, bool]:
        import asyncio

        return {"debug": asyncio.get_running_loop().get_debug()}

    @app.middleware("http")
    async def observe_context_checks(request, call_next):
        if request.method != "POST" or request.url.path != "/v1/context/check":
            return await call_next(request)
        token = timing.set([]) if timing is not None else None
        try:
            response = await call_next(request)
            record = {"event": "core_context_check", "status": response.status_code}
            if timing is not None:
                record["audit_batches_ns"] = timing.get()
            print(json.dumps(record), flush=True)
        finally:
            if timing is not None and token is not None:
                timing.reset(token)
        return response

    uvicorn.run(app, host="127.0.0.1", port=int(port), access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
