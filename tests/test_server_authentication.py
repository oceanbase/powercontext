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
import os
import threading
from hashlib import sha256
from pathlib import Path

import pytest

from powercontext.server.authentication import (
    AuthenticationRejectedError,
    AuthenticationRequest,
    AuthenticationUnavailableError,
    MultiBearerAuthenticationProvider,
)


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


@pytest.mark.parametrize("invalid_id", [42, " padded "])
def test_invalid_credential_id_only_affects_the_matching_identity(tmp_path, invalid_id):
    path = tmp_path / "identities.json"

    def rotate(valid_token):
        identities = [
            {
                "credential_id": credential_id,
                "token_digest": sha256(token.encode()).hexdigest(),
                "subject": {"type": "service", "id": subject},
            }
            for token, credential_id, subject in [(valid_token, "client", "valid"), ("bad", invalid_id, "other")]
        ]
        replacement = tmp_path / "new.json"
        replacement.write_text(json.dumps({"identities": identities}))
        replacement.chmod(0o600)
        replacement.replace(path)

    async def scenario():
        rotate("old")
        provider = MultiBearerAuthenticationProvider(path)

        async def authenticate(token):
            return await provider.authenticate(
                AuthenticationRequest("http", {"authorization": f"Bearer {token}"}, None)
            )

        assert (await authenticate("old")).credential_id == "client"
        rotate("new")
        with pytest.raises(AuthenticationRejectedError):
            await authenticate("old")
        assert (await authenticate("new")).subject.id == "valid"
        with pytest.raises(AuthenticationUnavailableError):
            await authenticate("bad")

    asyncio.run(scenario())


def test_bearer_rotation_and_invalid_files_never_reuse_previous_authority(tmp_path):
    path = tmp_path / "identities.json"

    def rotate(token):
        replacement = tmp_path / "new.json"
        replacement.write_text(
            json.dumps({
                "identities": [
                    {
                        "credential_id": "client",
                        "token_digest": sha256(token.encode()).hexdigest(),
                        "subject": {"type": "service", "id": token},
                    }
                ]
            })
        )
        replacement.chmod(0o600)
        os.utime(replacement, (100, 100))
        replacement.replace(path)

    async def scenario():
        rotate("old")
        provider = MultiBearerAuthenticationProvider(path)

        async def authenticate(token):
            return await provider.authenticate(
                AuthenticationRequest("http", {"authorization": f"Bearer {token}"}, None)
            )

        assert (await authenticate("old")).subject.id == "old"
        rotate("new")
        with pytest.raises(AuthenticationRejectedError):
            await authenticate("old")
        assert (await authenticate("new")).subject.id == "new"
        if os.name == "posix":
            path.chmod(0o644)
            with pytest.raises(AuthenticationUnavailableError):
                await authenticate("new")
            path.chmod(0o600)
            target = path.rename(tmp_path / "target.json")
            path.symlink_to(target)
            with pytest.raises(AuthenticationUnavailableError):
                await authenticate("new")
            path.unlink()
        path.write_text("{}")
        path.chmod(0o600)
        with pytest.raises(AuthenticationUnavailableError):
            await authenticate("new")
        path.unlink()
        with pytest.raises(AuthenticationUnavailableError):
            await authenticate("new")

    asyncio.run(scenario())


def test_identity_rotation_with_unchanged_size_and_mtime_applies_to_the_next_request(tmp_path):
    path = tmp_path / "identities.json"

    def configure(name: str) -> None:
        identity = {
            "credential_id": name,
            "token_digest": sha256(name.encode()).hexdigest(),
            "subject": {"type": "user", "id": name},
        }
        path.write_text(json.dumps({"identities": [identity]}), encoding="utf-8")
        path.chmod(0o600)

    def request(name: str) -> AuthenticationRequest:
        return AuthenticationRequest("http", {"authorization": f"Bearer {name}"}, None)

    async def scenario():
        configure("first")
        provider = MultiBearerAuthenticationProvider(path)
        assert (await provider.authenticate(request("first"))).subject.id == "first"
        before = path.stat()
        configure("other")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert path.stat().st_size == before.st_size
        with pytest.raises(AuthenticationRejectedError):
            await provider.authenticate(request("first"))
        current = await provider.authenticate(request("other"))
        assert current.subject.id == current.credential_id == "other"
        assert provider.principals() == (current.subject,)

        if os.name == "posix":
            path.chmod(0o644)
            with pytest.raises(AuthenticationUnavailableError):
                await provider.authenticate(request("other"))
            assert not (await provider.readiness()).ready
            path.chmod(0o600)
        path.write_text("{}", encoding="utf-8")
        with pytest.raises(AuthenticationUnavailableError):
            await provider.authenticate(request("other"))
        configure("other")
        assert await provider.authenticate(request("other")) == current

    asyncio.run(scenario())
