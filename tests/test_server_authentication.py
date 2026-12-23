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

import asyncio
import json
import threading
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

import httpx
import pytest
from pydantic import SecretStr

from powercontext.server.authentication import (
    AuthenticationRejectedError,
    AuthenticationRequest,
    MultiBearerAuthenticationProvider,
)
from powercontext.server.factory import create_server_app
from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, HttpConfig, ServerSettings


@pytest.mark.parametrize("prefix", ["pc_pat_", "pc_sess_"])
def test_reserved_deployment_secret_is_rejected_before_startup(prefix, monkeypatch):
    secret = prefix + "reserved-example"
    monkeypatch.setenv("POWERCONTEXT_SERVER_AUTH_TOKEN", secret)
    with pytest.raises(ValueError, match="Reserved bearer credential prefix") as exc:
        ServerSettings()
    assert secret not in str(exc.value)


@pytest.mark.anyio
@pytest.mark.parametrize("prefix", ["pc_sess_", "pc_pat_"])
async def test_deployment_providers_never_accept_reserved_credentials(tmp_path, prefix):
    token = prefix + token_urlsafe(32)
    path = tmp_path / "identities.json"
    identity = {
        "credential_id": "admin",
        "token_digest": sha256(token.encode()).hexdigest(),
        "subject": {"type": "service", "id": "server-token"},
    }
    path.write_text(json.dumps({"identities": [identity]}))
    path.chmod(0o600)
    provider = MultiBearerAuthenticationProvider(path)
    with pytest.raises(AuthenticationRejectedError):
        await provider.authenticate(AuthenticationRequest("http", {"authorization": "Bearer " + token}, None))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("listener", "peer", "host"),
    [
        ("192.0.2.1", "127.0.0.1", "localhost"),
        ("127.0.0.1", "192.0.2.1", "localhost"),
        ("127.0.0.1", "127.0.0.1", "example.test"),
    ],
)
async def test_plaintext_login_requires_loopback_at_each_boundary(listener, peer, host):
    settings = ServerSettings(
        http=HttpConfig(host=listener),
        access=AccessControlConfig(mode="enforced"),
        auth=BearerAuthConfig(token=SecretStr(token_urlsafe(32))),
    )
    transport = httpx.ASGITransport(app=create_server_app(settings=settings), client=(peer, 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://" + host) as client:
        credentials = {"email": "member@example.test", "password": token_urlsafe(24)}
        result = await client.post("/v1/auth/login", json=credentials, headers={"X-Forwarded-Proto": "https"})
        assert result.status_code == 400 and result.json()["error"]["code"] == "https_required"
        assert not result.cookies and result.headers["cache-control"] == "no-store"


def test_timed_out_identity_probes_share_the_inflight_read_and_observe_rotation(tmp_path, monkeypatch):
    path = tmp_path / "identities.json"
    identity = {"credential_id": "client", "token_digest": "0" * 64, "subject": {"type": "service", "id": "client"}}
    valid = json.dumps({"identities": [identity]})
    path.write_text(valid)
    path.chmod(0o600)
    provider = MultiBearerAuthenticationProvider(path)

    async def scenario():
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        read_text = Path.read_text
        reads = []

        def read(file, *args, **kwargs):
            if file == path:
                reads.append(file)
                loop.call_soon_threadsafe(started.set)
                assert release.wait(10)
            return read_text(file, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)
        first = asyncio.create_task(provider.readiness())
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(first, timeout=0.02)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(provider.readiness(), timeout=0.02)
            remaining = [asyncio.create_task(provider.readiness()) for _ in range(2)]
            await asyncio.sleep(0)
        finally:
            release.set()

        assert all(result.ready for result in await asyncio.gather(*remaining))
        assert reads == [path]
        path.write_text("{}")
        assert not (await provider.readiness()).ready
        path.write_text(valid)
        assert (await provider.readiness()).ready

    asyncio.run(scenario())
