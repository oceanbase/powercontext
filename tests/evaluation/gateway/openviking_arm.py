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
"""Run a pinned OpenViking Gateway against a loopback memory fixture and Responses bridge."""

import socket
import threading
import time
from contextlib import contextmanager
from importlib import import_module

import uvicorn


@contextmanager
def managed(directory, bridge, token, model, threshold):
    create_app = import_module("openviking_gateway.app").create_app
    config_type = import_module("openviking_gateway.config").GatewayConfig
    policy = {
        "gateway_tools": False,
        "capture": False,
        "profile": False,
        "soul": False,
        "compaction": True,
        "context_window": round(threshold / 0.9),
        "compaction_threshold": 0.9,
        "summary_max_tokens": 1024,
    }
    upstream = {
        "name": "bench",
        "protocol": "responses",
        "base_url": bridge + "/v1",
        "api_key": token,
        "models": [model],
    }
    config = config_type.model_validate({
        "storage_path": str(directory / "ov"),
        "management_api": False,
        "openviking_keys": True,
        "tenancy": "key",
        "default_upstreams": {"bench": upstream},
        "default_profile": policy,
    })
    app = create_app(config, openviking_url=bridge)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
        th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        th.start()
        start = time.monotonic()
        while not server.started:
            if not th.is_alive() or time.monotonic() - start > 10:
                raise RuntimeError("startup")
            time.sleep(0.05)
        try:
            yield "http://127.0.0.1:" + str(sock.getsockname()[1])
        finally:
            server.should_exit = True
            th.join(8)
