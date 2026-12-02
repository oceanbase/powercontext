#!/usr/bin/env python3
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

"""Pass the runner's container network and cache configuration to its BuildKit daemon."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit


def mask(value: str) -> None:
    if value:
        escaped = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::add-mask::{escaped}", flush=True)


def configure() -> dict[str, str]:
    """Prepare setup-buildx inputs without changing the Docker client or daemon."""
    config_path = Path(os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))) / "config.json"
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    proxies = config.get("proxies", {}).get("default", {})
    bridge_proxy = os.environ.get("CI_DOCKER_PROXY_URL", "")
    environment: dict[str, str] = {}
    for field, name, fallback in (
        ("httpProxy", "HTTP_PROXY", bridge_proxy),
        ("httpsProxy", "HTTPS_PROXY", bridge_proxy),
        ("noProxy", "NO_PROXY", os.environ.get("CI_DOCKER_NO_PROXY", "")),
    ):
        value = proxies.get(field, fallback)
        if value:
            if field != "noProxy":
                parsed = urlsplit(value)
                if parsed.username or parsed.password:
                    mask(value)
            environment[name] = value
            environment[name.lower()] = value

    cache = {
        name: os.environ.get(f"PC_CI_CACHE_{name}", "")
        for name in ("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY", "SECRET_KEY")
    }
    mask(cache["ACCESS_KEY"])
    mask(cache["SECRET_KEY"])
    cache_backend = "none"
    if all(cache.values()):
        cache_backend = "s3"
        environment.update(
            AWS_ACCESS_KEY_ID=cache["ACCESS_KEY"],
            AWS_SECRET_ACCESS_KEY=cache["SECRET_KEY"],
            AWS_REGION=cache["REGION"],
        )

    # The action preserves each quoted line; Buildx parses each --driver-opt as CSV.
    # Quote the whole key=value field so comma-separated NO_PROXY remains one option.
    options = io.StringIO()
    writer = csv.writer(options, lineterminator="\n")
    for name, value in environment.items():
        writer.writerow([f"env.{name}={value}"])

    mirrors = (
        json.loads(
            subprocess.check_output(
                ["docker", "info", "--format", "{{json .RegistryConfig.Mirrors}}"],  # noqa: S607 - use the runner's Docker CLI
                text=True,
            )
        )
        or []
    )
    buildkit_config = ""
    if mirrors:
        registries = [urlsplit(mirror) for mirror in mirrors]
        mirror_names = [registry.netloc + registry.path.rstrip("/") for registry in registries]
        content = [f'[registry."docker.io"]\nmirrors = {json.dumps(mirror_names)}\n']
        for host in dict.fromkeys(registry.netloc for registry in registries if registry.scheme == "http"):
            content.append(f"[registry.{json.dumps(host)}]\nhttp = true\n")
        # BuildKit tries the configured mirrors before its normal official registry.
        with tempfile.NamedTemporaryFile(
            mode="w", prefix="powercontext-buildkit-", suffix=".toml", dir=os.environ["RUNNER_TEMP"], delete=False
        ) as stream:
            stream.write("\n".join(content))
            buildkit_config = stream.name
    return {
        "driver-opts": options.getvalue().rstrip("\n"),
        "buildkitd-config": buildkit_config,
        "cache-backend": cache_backend,
    }


def main() -> None:
    values = configure()
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for name, value in values.items():
            delimiter = f"buildx_{uuid.uuid4().hex}"
            output.write(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")


if __name__ == "__main__":
    main()
