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

"""Exercise the normal Server CLI with separate local or SSH-forwarded tool clients."""

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from select import select

import pytest

from powercontext.server.gateway_sessions import PREFIX
from tests.e2e import test_server_uds as uds

pytestmark = pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="requires Unix sockets")
_WORKER = Path(__file__).with_name("gateway_tool_worker.py")
_EPOCHS = "/_powercontext/private/gateway-epochs"
_TOOLS = PREFIX + "/tools/"


@contextmanager
def _command(host, sock):
    if not host:
        yield [sys.executable, str(_WORKER), str(sock)]
        return
    assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", host)
    ssh = [
        "ssh",
        "-T",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oExitOnForwardFailure=yes",
        "-oConnectTimeout=10",
        "-oControlPath=none",
        "-oForwardAgent=no",
        "-oForwardX11=no",
    ]
    directory = subprocess.check_output(
        [*ssh, host, "mktemp -d /tmp/pc-tools.XXXXXXXXXX"], timeout=20, text=True
    ).strip()
    assert re.fullmatch(r"/tmp/pc-tools\.[a-zA-Z0-9]{10}", directory)  # noqa: S108 - validates the private directory returned by mktemp
    remote = directory + "/state.sock"
    try:
        yield [*ssh, "-R", f"{remote}:{sock}", host, shlex.join(["python3", "-c", _WORKER.read_text(), remote])]
    finally:
        subprocess.run([*ssh, host, f"rm -f {remote} && rmdir {directory}"], timeout=20, check=True)


def _line(worker):
    assert select([worker.stdout], [], [], 30)[0], "worker did not respond"
    line = worker.stdout.readline().strip()
    assert line
    return line


def _send(worker, line):
    worker.stdin.write(line + "\n")
    worker.stdin.flush()


def _race(hosts, sock, headers, call, action):
    with ExitStack() as stack:
        workers = []
        for host in hosts:
            command = stack.enter_context(_command(host, sock))
            worker = stack.enter_context(
                subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            )
            stack.callback(worker.kill)
            workers.append(worker)
        boots = [_line(worker) for worker in workers]
        if hosts[0]:
            assert "local" not in boots and len(set(boots)) == 2, "two distinct Linux hosts required"
        # Release both only once both processes have reached the barrier.
        for worker in workers:
            _send(worker, json.dumps({"headers": headers, "body": call, "path": _TOOLS + "claim"}))
        states = [_line(worker) for worker in workers]
        if action in ("completed", "pending"):
            assert states == [action, action]
            for worker in workers:
                assert worker.wait(timeout=25) == 0
            return
        assert sorted(states) == ["claimed", "pending"]
        winner = workers[states.index("claimed")]
        _send(winner, action)
        assert winner.wait(timeout=25) == (71 if action == "crash" else 72)
        assert workers[states.index("pending")].wait(timeout=25) == 0


def test_server_tool_recovery(tmp_path, short_tmp_path):
    hosts = ["", ""]
    if "PC_TEST_TOOL_SSH_HOSTS" in os.environ:
        hosts = os.environ["PC_TEST_TOOL_SSH_HOSTS"].split(",")
        assert len(hosts) == 2 and all(hosts) and hosts[0] != hosts[1]
    env = uds._environment(tmp_path)
    token = secrets.token_hex(32)
    env["POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN"] = token
    env["POWERCONTEXT_SERVER_GATEWAY_TOOL_KEY"] = secrets.token_hex(32)
    sock = short_tmp_path / "tools.sock"
    env["POWERCONTEXT_SERVER_HTTP_UDS"] = str(sock)
    headers = {**uds._HEADERS, "X-PowerContext-Gateway-State": token, "Content-Type": "application/json"}
    with uds._running_server(tmp_path, sock, env, from_environment=True) as (server, client):
        scope = (
            client
            .post("/v1/scopes", json={"title": "Tools", "summary": "Recovery", "idempotency_key": "tools"})
            .raise_for_status()
            .json()["scope_id"]
        )
        for role in ("scope.contributor", "gateway.user"):
            client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": "server-token"},
                    "resource": {"type": "scope", "scope_id": scope},
                    "role": role,
                    "idempotency_key": role,
                },
            ).raise_for_status()
        generation = client.get(_EPOCHS + "/process", headers=headers).raise_for_status().json()["generation"]
        session = {"scope_id": scope, "conversation_id": "powercontext:race", "generation": generation}
        epoch = (
            client
            .post(
                _EPOCHS + "/open",
                headers=headers,
                json={
                    **session,
                    "establishment_reference": "start",
                    "expires_at": int(time.time()) + 3600,
                    "compatibility": "chat",
                },
            )
            .raise_for_status()
            .json()
        )
        call = {
            **session,
            "handle": epoch["handle"],
            "thread": "thread",
            "turn": "first",
            "call": "call",
            "signature": "a" * 64,
        }
        assert client.post(_TOOLS + "claim", json=call).status_code == 403
        assert client.post(_TOOLS + "claim", json=call, headers={**headers, "Authorization": ""}).status_code == 401
        for route in ("/blocks/put", "/compaction/adopt"):
            assert client.post(PREFIX + route, headers=headers, json={}).status_code == 404
        _race(hosts, sock, headers, call, "complete")
        _race(hosts, sock, headers, {**call, "turn": "second"}, "crash")
        server.kill()
        server.wait(timeout=10)
    disabled = env.copy()
    del disabled["POWERCONTEXT_SERVER_GATEWAY_TOOL_KEY"]
    with uds._running_server(tmp_path, sock, disabled, from_environment=True) as (_, client):
        assert client.post(_TOOLS + "claim", headers=headers, json=call).status_code == 404

    wrong_key = {**env, "POWERCONTEXT_SERVER_GATEWAY_TOOL_KEY": secrets.token_hex(32)}
    with uds._running_server(tmp_path, sock, wrong_key, from_environment=True) as (_, client):
        current = client.get(_EPOCHS + "/process", headers=headers).raise_for_status().json()["generation"]
        rejected = client.post(_TOOLS + "claim", headers=headers, json={**call, "generation": current})
        assert rejected.status_code == 409
        assert rejected.json() == {"detail": "tool_conflict"}

    with uds._running_server(tmp_path, sock, env, from_environment=True) as (_, client):
        assert client.post(_TOOLS + "claim", headers=headers, json=call).status_code == 412
        call["generation"] = client.get(_EPOCHS + "/process", headers=headers).raise_for_status().json()["generation"]
        replay = client.post(_TOOLS + "claim", headers=headers, json=call).raise_for_status().json()
        assert replay == {"state": "completed", "result": {"success": True, "value": "durable"}}
        second = {**call, "turn": "second"}
        pending = client.post(_TOOLS + "claim", headers=headers, json=second).raise_for_status().json()
        assert pending["state"] == "pending" and "owner" not in pending
        assert client.post(_TOOLS + "status", headers=headers, json=second).json() == pending
        _race(hosts, sock, headers, call, "completed")
        _race(hosts, sock, headers, second, "pending")
