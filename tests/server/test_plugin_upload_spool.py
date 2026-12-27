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

"""Plugin API limits, reload and reservation lifetime across ASGI and host calls."""

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from powercontext.builtin.plugins.host_protocol import SpoolBodyRef
from powercontext.plugins import Route
from powercontext.server.app import PluginCallError, call_plugin_api, create_app
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from powercontext.server.upload_spool import UploadSpoolManager
from tests.test_server_http_limits import _invoke

URL = "/v1/plugins/files/api/upload"


def route(body="binary", limit=None):
    return Route(
        method="POST", path="/upload", access="authenticated", handler="upload", body=body, max_body_bytes=limit
    )


def mount(app, root, handler, **limits):
    spool = UploadSpoolManager(root, **limits)
    app.state.upload_spool = spool
    versions = [SimpleNamespace(spec=SimpleNamespace(api=SimpleNamespace(routes=[route()])))]
    app.state.plugin_manager = SimpleNamespace(
        loaded_manifest=lambda name: versions[-1], host=lambda name: SimpleNamespace(call=handler)
    )
    return spool, versions


def test_streaming_limits_and_release(tmp_path):
    async def host(method, *, body, **kwargs):
        assert isinstance(body, SpoolBodyRef)
        file = Path(body.path)
        assert stat.S_IMODE((await asyncio.to_thread(file.stat)).st_mode) == 0o600
        assert body.size == 1024 and await asyncio.to_thread(file.read_bytes) == b"x" * 1024
        return SimpleNamespace(outcome="ok", result=("none",))

    async def scenario():
        app = create_server_app(settings=ServerSettings(plugin_api_max_body_bytes=1024, mcp=McpConfig(enabled=False)))
        spool, _ = mount(app, tmp_path, host, max_in_flight_bytes=1024)
        try:
            for header in ([], [(b"content-length", b"bad")], [(b"content-length", b"1")]):
                out, reads = await _invoke(app, [b"x" * 1024, b"x", b"unused"], headers=header, path=URL)
                assert reads == 2 and out[0]["status"] == 413
                assert json.loads(out[1]["body"])["error"]["code"] == "request_too_large"
                assert not list(tmp_path.rglob("*.spool"))
                out, _ = await _invoke(app, [b"x" * 1024], headers=header, path=URL)
                assert out[0]["status"] == 204
            out, reads = await _invoke(
                app, headers=[(b"content-length", b"bad"), (b"content-length", b"1025")], path=URL
            )
            assert reads == 0 and out[0]["status"] == 413
        finally:
            spool.close()

    asyncio.run(scenario())


def test_backpressure_and_cancellation(tmp_path):
    async def scenario():
        blocked = asyncio.Event()

        async def host(method, **kwargs):
            blocked.set()
            await asyncio.Event().wait()

        app = create_app()
        spool, _ = mount(app, tmp_path, host, max_concurrent_spools=2, max_in_flight_bytes=5)

        async def upload(data):
            async def receive():
                return {"type": "http.request", "body": data}

            return await call_plugin_api(
                "files",
                "upload",
                Request({"type": "http", "method": "POST", "app": app, "headers": [], "query_string": b""}, receive),
            )

        task = asyncio.create_task(upload(b"1234"))
        await asyncio.wait_for(blocked.wait(), 5)
        try:
            for _ in range(2):
                result = await upload(b"12")
                assert result.status_code == 503 and result.headers["Retry-After"] == "1"
            with spool.reserve():
                assert (await upload(b"")).status_code == 503
            assert len(list(tmp_path.rglob("*.spool"))) == 1
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not list(tmp_path.rglob("*.spool"))
        spool.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("new_body", "limit"), [("binary", 1), ("json", 3)])
def test_reload_stream_once(tmp_path, new_body, limit):
    async def host(method, *, body, **kwargs):
        assert body == {}
        return SimpleNamespace(outcome="ok", result=("none",))

    app = create_app()
    spool, versions = mount(app, tmp_path, host)
    messages = iter([b"{", b"}"])

    async def receive():
        chunk = next(messages)
        versions.append(SimpleNamespace(spec=SimpleNamespace(api=SimpleNamespace(routes=[route(new_body, limit)]))))
        return {"type": "http.request", "body": chunk, "more_body": chunk == b"{"}

    request = Request({"type": "http", "app": app, "method": "POST", "headers": [], "query_string": b""}, receive)
    if limit == 1:
        with pytest.raises(PluginCallError) as exc:
            asyncio.run(call_plugin_api("files", "upload", request))
        assert exc.value.status == 413
    else:
        assert asyncio.run(call_plugin_api("files", "upload", request)).status_code == 204
    assert not list(tmp_path.rglob("*.spool"))
    spool.close()


def test_restart_reclaims_only_abandoned_spools(tmp_path):
    abandoned = tmp_path / "123-aaaaaaaaaaaa"
    abandoned.mkdir()
    (abandoned / "upload.spool").touch()
    abandoned.with_suffix(".lock").touch()
    live = UploadSpoolManager(tmp_path)
    other = UploadSpoolManager(tmp_path)
    active = live.open() / "live.spool"
    active.touch()
    other.open()
    assert active.exists() and not abandoned.exists()
    live.close()
    other.close()
    assert not list(tmp_path.iterdir())
