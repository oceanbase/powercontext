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

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1]


@pytest.fixture
def configure(tmp_path):
    docker_config = tmp_path / "docker-config"
    docker_config.mkdir()
    config_path = docker_config / "config.json"
    commands = tmp_path / "bin"
    commands.mkdir()
    docker = commands / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import os,sys\n"
        "if sys.argv[1] != 'info':\n"
        "    raise SystemExit('configuration must not mutate the Docker daemon')\n"
        "print(os.environ.get('TEST_DOCKER_MIRRORS', '[]'))\n"
    )
    docker.chmod(0o755)
    output = tmp_path / "github-output"
    temporary = tmp_path / "runner-temp"
    temporary.mkdir()

    def run(config=None, environment=None, mirrors=None):
        if config is not None:
            config_path.write_text(json.dumps(config))
        before = config_path.read_bytes() if config_path.exists() else None
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("CI_DOCKER_", "PC_CI_CACHE_", "AWS_"))
        }
        env.update(
            PATH=str(commands) + os.pathsep + os.environ["PATH"],
            DOCKER_CONFIG=str(docker_config),
            RUNNER_TEMP=str(temporary),
            GITHUB_OUTPUT=str(output),
            TEST_DOCKER_MIRRORS=json.dumps(mirrors or []),
            # These are reachable from the outer daemon, not an inner builder.
            HTTP_PROXY="http://127.0.0.1:7890",
            HTTPS_PROXY="http://127.0.0.1:7890",
        )
        env.update(environment or {})
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_buildx.py")],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        values = {}
        lines = iter(output.read_text().splitlines())
        for line in lines:
            if "<<" in line:
                key, delimiter = line.split("<<", 1)
                body = []
                for following in lines:
                    if following == delimiter:
                        break
                    body.append(following)
                values[key] = "\n".join(body)
            else:
                key, value = line.split("=", 1)
                values[key] = value
        options = {}
        # setup-buildx preserves each quoted line, then Buildx parses it as CSV.
        for fields in csv.reader(values["driver-opts"].splitlines(), strict=True):
            assert len(fields) == 1, "one builder option must survive comma parsing"
            key, value = fields[0].split("=", 1)
            options[key] = value
        buildkit = tomllib.loads(Path(values["buildkitd-config"]).read_text()) if values["buildkitd-config"] else {}
        after = config_path.read_bytes() if config_path.exists() else None
        assert after == before, "configuring BuildKit must preserve Docker client configuration"
        return SimpleNamespace(options=options, buildkit=buildkit, outputs=values, log=result.stdout)

    return run


def test_client_proxy_is_inherited_by_builder_daemon_not_only_dockerfile_build_arguments(configure):
    result = configure(
        {
            "proxies": {
                "default": {"httpProxy": "http://bridge.example:7890", "httpsProxy": "http://secure.example:7890"}
            }
        },
        {"CI_DOCKER_PROXY_URL": "http://fallback.example:7890"},
    )

    assert result.options == {
        "env.HTTP_PROXY": "http://bridge.example:7890",
        "env.http_proxy": "http://bridge.example:7890",
        "env.HTTPS_PROXY": "http://secure.example:7890",
        "env.https_proxy": "http://secure.example:7890",
    }


def test_bridge_environment_fallback_preserves_comma_separated_bypass_as_one_driver_option(configure):
    bypass = "localhost,127.0.0.1,::1,.svc,10.0.0.0/8"
    result = configure(environment={"CI_DOCKER_PROXY_URL": "http://bridge.example:7890", "CI_DOCKER_NO_PROXY": bypass})

    assert result.options["env.HTTP_PROXY"] == "http://bridge.example:7890"
    assert result.options["env.NO_PROXY"] == bypass
    assert result.options["env.no_proxy"] == bypass
    assert "127.0.0.1:7890" not in result.outputs["driver-opts"]


def test_unconfigured_runner_keeps_default_network_and_cache_behavior(configure):
    result = configure()

    assert result.options == {}
    assert result.buildkit == {}
    assert result.outputs["buildkitd-config"] == ""
    assert result.outputs["cache-backend"] == "none"


def test_daemon_registry_mirrors_are_inherited_without_disabling_official_fallback(configure):
    result = configure(mirrors=["http://cache.example:5000/", "https://mirror.example/dockerhub/"])

    assert result.buildkit == {
        "registry": {
            "docker.io": {"mirrors": ["cache.example:5000", "mirror.example/dockerhub"]},
            "cache.example:5000": {"http": True},
        }
    }


def test_authenticated_proxy_is_registered_for_log_masking(configure):
    proxy = "http://proxy-user:proxy-secret@bridge.example:7890"
    result = configure({"proxies": {"default": {"httpProxy": proxy, "httpsProxy": proxy}}})

    assert result.options["env.HTTPS_PROXY"] == proxy
    assert f"::add-mask::{proxy}" in result.log
    assert all(line.startswith("::add-mask::") for line in result.log.splitlines())


def test_complete_shared_cache_configuration_supplies_credentials_only_to_builder(configure):
    result = configure(
        environment={
            "PC_CI_CACHE_ENDPOINT": "http://cache.example:8333",
            "PC_CI_CACHE_BUCKET": "ci-cache",
            "PC_CI_CACHE_REGION": "us-east-1",
            "PC_CI_CACHE_ACCESS_KEY": "test-access",
            "PC_CI_CACHE_SECRET_KEY": "test-secret",
        }
    )

    assert result.outputs["cache-backend"] == "s3"
    assert result.options == {
        "env.AWS_ACCESS_KEY_ID": "test-access",
        "env.AWS_SECRET_ACCESS_KEY": "test-secret",
        "env.AWS_REGION": "us-east-1",
    }
    assert "::add-mask::test-access" in result.log
    assert "::add-mask::test-secret" in result.log


def test_partial_shared_cache_configuration_does_not_export_credentials_or_fail(configure):
    result = configure(environment={"PC_CI_CACHE_ACCESS_KEY": "test-access", "PC_CI_CACHE_SECRET_KEY": "test-secret"})

    assert result.outputs["cache-backend"] == "none"
    assert not any(key.startswith("env.AWS_") for key in result.options)
