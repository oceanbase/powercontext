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

import os
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

import uvicorn

PIN = "a5b735a42162cab72f94c22707ffca692018f30f"


def preflight():
    git = shutil.which("git")
    if not git:
        raise FileNotFoundError("git")
    root = Path(os.environ["OV"]).resolve(strict=True)
    package = root / "openviking_gateway"
    if (
        not package.is_dir()
        or subprocess.check_output([git, "-C", str(root), "rev-parse", "HEAD"], text=True).strip() != PIN
    ):
        message = "unexpected OpenViking checkout"
        raise RuntimeError(message)
    if subprocess.check_output([git, "-C", str(root), "status", "--porcelain", "--", "openviking_gateway"]):
        message = "modified OpenViking package"
        raise RuntimeError(message)
    for name in ("app", "config", "kernel", "compaction"):
        module = import_module(f"openviking_gateway.{name}")
        if not module.__file__ or Path(module.__file__).resolve() != package / f"{name}.py":
            message = "unexpected OpenViking import"
            raise RuntimeError(message)


def observe_cuts(compact, active_cut, report):
    identities = {}

    async def observed(kernel, request, *args, **kwargs):
        before = active_cut(request)
        result = await compact(kernel, request, *args, **kwargs)
        after = active_cut(request)
        failed = bool(request.metrics.get("compaction_failed"))
        if after > before or failed:
            # Keep the actual capture anchor local to this session.
            anchor = request.capture_chain[after] if after >= 0 else None
            ordinal = identities.setdefault(anchor, len(identities) + 1) if anchor is not None else None
            report(cut=ordinal, failed=failed, applied=after > before)
        return result

    return observed


@contextmanager
def managed(directory, bridge, token, model, threshold, report):
    preflight()
    kernel = import_module("openviking_gateway.kernel").MemoryKernel
    active_cut = import_module("openviking_gateway.compaction").active_cut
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
    with patch.object(kernel, "compact", observe_cuts(kernel.compact, active_cut, report)), socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
        th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        th.start()
        start = time.monotonic()
        while not server.started:
            if not th.is_alive() or time.monotonic() - start > 10:
                message = "startup"
                raise RuntimeError(message)
            time.sleep(0.05)
        try:
            yield "http://127.0.0.1:" + str(sock.getsockname()[1])
        finally:
            server.should_exit = True
            th.join(8)
