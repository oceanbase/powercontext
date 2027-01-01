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

"""Real CLI startup must budget only Topic work the deployment can run."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from tests.e2e.server_startup import SERVER_STARTUP_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("context_tokens", "families", "starts"),
    [(2048, [], True), (2048, ["topic-memory"], False), (2048, None, False), (4096, ["topic-memory"], True)],
    ids=["disabled-small", "enabled-small", "inferred-small", "enabled-sufficient"],
)
def test_real_server_topic_capacity_before_provider_io(tmp_path, context_tokens, families, starts):
    requests = []

    class ProviderSink(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(503)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib override signature
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ProviderSink) as provider:
        thread = Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith(("POWERCONTEXT_", "OPENAI_", "OTEL_"))
        }
        environment.update({
            "POWERCONTEXT_HOME": str(tmp_path / "home"),
            "POWERCONTEXT_SERVER_DATABASE_KIND": "sqlite",
            "POWERCONTEXT_SERVER_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}",
            "POWERCONTEXT_SERVER_ACCESS_MODE": "enforced",
            "POWERCONTEXT_SERVER_AUTH_TOKEN": "local-startup-test-token",
            "POWERCONTEXT_SERVER_MCP_ENABLED": "false",
            "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "false",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:local",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_CONTEXT_WINDOW_TOKENS": str(context_tokens),
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": f"http://127.0.0.1:{provider.server_port}/v1",
            "OPENAI_API_KEY": "local-test-only",
            "NO_PROXY": "127.0.0.1,localhost",
        })
        if families is not None:
            environment["POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES"] = json.dumps(families)
        log = tmp_path / "server.log"
        try:
            with log.open("w", encoding="utf-8") as output:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        "from powercontext.cli.app import main; main()",
                        "server",
                        "run",
                        "--no-env-file",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                    ],
                    cwd=tmp_path,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                )
                try:
                    if not starts:
                        # Uvicorn exits with 3 when runtime assembly rejects application startup.
                        assert process.wait(timeout=SERVER_STARTUP_TIMEOUT_SECONDS) == 3, log.read_text(
                            encoding="utf-8"
                        )
                        assert "Topic Memory generation budget is not executable" in log.read_text(encoding="utf-8")
                        assert requests == []
                    else:
                        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=2) as client:
                            deadline = time.monotonic() + SERVER_STARTUP_TIMEOUT_SECONDS
                            while True:
                                assert process.poll() is None, log.read_text(encoding="utf-8")
                                try:
                                    response = client.get(
                                        "/v1/capabilities", headers={"Authorization": "Bearer local-startup-test-token"}
                                    )
                                    if response.status_code == 200:
                                        break
                                except httpx.TransportError:
                                    pass
                                assert time.monotonic() < deadline, log.read_text(encoding="utf-8")
                                time.sleep(0.05)
                            assert (
                                client.get(
                                    "/health/live", headers={"Authorization": "Bearer local-startup-test-token"}
                                ).status_code
                                == 200
                            )
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=10)
        finally:
            provider.shutdown()
            thread.join(timeout=5)
