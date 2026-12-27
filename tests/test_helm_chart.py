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

"""Deployment configuration contracts rendered by Helm."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from powercontext.server.settings import ServerSettings

CHART = Path(__file__).resolve().parents[1] / "deploy/helm/powercontext"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="Helm is required")
SECRETS = {
    "database-url": "mysql+aoceanbase://test:test@localhost:2881/test?charset=utf8mb4",
    "bearer-token": "helm-test-token",
    "cursor-signing-secret": "x" * 32,
    "redis-url": "redis://:helm-test-password@redis.example.com:6379/0",
}
QUEUE_SETTINGS = {
    "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE",
    "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE_REDIS_URL",
}


def render(*overrides, release="test", values=None):
    command = [
        "helm",
        "template",
        release,
        str(CHART),
        "--set",
        "image.repository=example/powercontext",
        "--set",
        "image.tag=revision",
        "--set",
        "existingSecret=credentials",
    ]
    if values is not None:
        command.extend(["--values", str(values)])
    for value in overrides:
        command.extend(["--set", value])
    return subprocess.run(command, text=True, capture_output=True, check=False)


def container_settings(monkeypatch, container):
    """The Server settings that a rendered container's environment produces, with the test Secret's values."""

    for key in os.environ:
        if key.startswith("POWERCONTEXT_SERVER_"):
            monkeypatch.delenv(key)
    for entry in container["env"]:
        value = entry.get("value")
        if value is None:
            ref = entry["valueFrom"]["secretKeyRef"]
            assert ref["name"] == "credentials"
            value = SECRETS[ref["key"]]
        monkeypatch.setenv(entry["name"], value)
    return ServerSettings()


def test_role_configuration_and_service_isolation(monkeypatch):
    result = render("api.replicas=2", "background.replicas=2")
    assert result.returncode == 0, result.stderr
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    deployments = [item for item in documents if item["kind"] == "Deployment"]
    assert {item["metadata"]["labels"]["app.kubernetes.io/component"] for item in deployments} == {"api", "background"}
    assert len(deployments) == 2
    service = next(item for item in documents if item["kind"] == "Service")
    assert service["spec"]["selector"]["app.kubernetes.io/component"] == "api"
    for deployment in deployments:
        role = deployment["metadata"]["labels"]["app.kubernetes.io/component"]
        spec = deployment["spec"]["template"]["spec"]
        container = spec["containers"][0]
        settings = container_settings(monkeypatch, container)
        assert settings.database.kind == "oceanbase"
        assert settings.runtime.artifact_processing_role == role
        assert settings.access.mode == "enforced"
        assert settings.auth.enabled
        assert settings.cursor_signing_secret is not None
        assert settings.cursor_signing_secret.get_secret_value() == SECRETS["cursor-signing-secret"]
        assert settings.external_skills.targets == ()
        assert spec["automountServiceAccountToken"] is False
        assert spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        assert deployment["spec"]["strategy"]["type"] == "Recreate"
        if role == "api":
            assert container["readinessProbe"]["httpGet"]["path"] == "/health/ready"
        else:
            assert "ports" not in container
            assert "readinessProbe" not in container


@pytest.mark.parametrize("queue", ["memory", "database", "redis"])
def test_only_background_pods_get_the_processing_queue(monkeypatch, queue):
    result = render(f"background.queue={queue}")
    assert result.returncode == 0, result.stderr
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    for deployment in (item for item in documents if item["kind"] == "Deployment"):
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        settings = container_settings(monkeypatch, container)
        names = {entry["name"] for entry in container["env"]}
        if deployment["metadata"]["labels"]["app.kubernetes.io/component"] == "api":
            # API Pods run no processing, and the Redis URL stays out of them.
            assert names.isdisjoint(QUEUE_SETTINGS)
            continue
        assert settings.runtime.artifact_processing_queue == queue
        url = settings.runtime.artifact_processing_queue_redis_url
        assert (url.get_secret_value() if url is not None else None) == (
            SECRETS["redis-url"] if queue == "redis" else None
        )


@pytest.mark.parametrize(
    "override",
    [
        "image.tag=latest",
        "image.repository=",
        "existingSecret=",
        "database.kind=sqlite",
        "api.replicas=-1",
        "background.maxWorkers=0",
        "background.queue=kafka",
        "secretKeys.redisUrl=",
        "ingress.enabled=true",
        "inference.POWERCONTEXT_SERVER_DATABASE_KIND=sqlite",
    ],
)
def test_unsupported_configuration_is_rejected(override):
    assert render(override).returncode != 0


def test_digest_and_ingress():
    digest = "sha256:" + "a" * 64
    result = render("image.digest=" + digest, "ingress.enabled=true", "ingress.host=context.example.com")
    assert result.returncode == 0, result.stderr
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    ingress = next(item for item in documents if item["kind"] == "Ingress")
    assert ingress["spec"]["rules"][0]["host"] == "context.example.com"
    for deployment in (item for item in documents if item["kind"] == "Deployment"):
        assert deployment["spec"]["template"]["spec"]["containers"][0]["image"].endswith("@" + digest)


def test_long_release_names_remain_distinct():
    names = []
    for suffix in ("b", "c"):
        result = render(release="a" * 52 + suffix)
        assert result.returncode == 0, result.stderr
        documents = [item for item in yaml.safe_load_all(result.stdout) if item]
        resources = {item["metadata"]["name"] for item in documents}
        assert all(len(name) <= 63 for name in resources)
        names.append(resources)
    assert names[0].isdisjoint(names[1])


@pytest.mark.parametrize("release", ["true", "false", "on", "off"])
def test_boolean_style_release_names_keep_string_labels_and_matching_selectors(release):
    result = render("ingress.enabled=true", "ingress.host=context.example.com", release=release)
    assert result.returncode == 0, result.stderr
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    for resource in documents:
        labels = resource["metadata"]["labels"]
        assert all(isinstance(value, str) for value in labels.values())
        assert labels["app.kubernetes.io/instance"] == release
    deployments = [item for item in documents if item["kind"] == "Deployment"]
    for deployment in deployments:
        selector = deployment["spec"]["selector"]["matchLabels"]
        pod_labels = deployment["spec"]["template"]["metadata"]["labels"]
        assert all(isinstance(value, str) for value in selector.values())
        assert all(isinstance(value, str) for value in pod_labels.values())
        assert selector["app.kubernetes.io/instance"] == release
        assert selector.items() <= pod_labels.items()
    service = next(item for item in documents if item["kind"] == "Service")
    selector = service["spec"]["selector"]
    assert all(isinstance(value, str) for value in selector.values())
    assert selector["app.kubernetes.io/instance"] == release
    selected_roles = {
        deployment["metadata"]["labels"]["app.kubernetes.io/component"]
        for deployment in deployments
        if selector.items() <= deployment["spec"]["template"]["metadata"]["labels"].items()
    }
    assert selected_roles == {"api"}


def test_acceptance_profile_renders_two_apis_and_one_background():
    result = render(values=CHART / "values-acceptance.yaml")
    assert result.returncode == 0, result.stderr
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    replicas = {}
    for deployment in (item for item in documents if item["kind"] == "Deployment"):
        role = deployment["metadata"]["labels"]["app.kubernetes.io/component"]
        replicas[role] = deployment["spec"]["replicas"]
        env = deployment["spec"]["template"]["spec"]["containers"][0]["env"]
        model = next(item for item in env if item["name"] == "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL")
        assert model["value"] == "test"
    assert replicas == {"api": 2, "background": 1}


def test_metadata_security_overrides_and_ingress_tls(tmp_path):
    values = tmp_path / "values.yaml"
    values.write_text(
        yaml.safe_dump({
            "commonLabels": {"cost-center": "platform"},
            "podAnnotations": {"prometheus.io/scrape": "true"},
            "podSecurityContext": {"runAsUser": None, "runAsGroup": None, "fsGroup": None},
            "securityContext": {"runAsUser": 20000},
            "ingress": {
                "enabled": True,
                "host": "context.example.com",
                "tls": [{"secretName": "context-tls", "hosts": ["context.example.com"]}],
            },
        })
    )
    result = render(values=values)
    assert result.returncode == 0, result.stderr
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    for resource in documents:
        assert resource["metadata"]["labels"]["cost-center"] == "platform"
        if resource["kind"] == "Deployment":
            template = resource["spec"]["template"]
            assert template["metadata"]["labels"]["cost-center"] == "platform"
            assert template["metadata"]["annotations"]["prometheus.io/scrape"] == "true"
            context = template["spec"]["securityContext"]
            assert not {"runAsUser", "runAsGroup", "fsGroup"} & context.keys()
            assert context["runAsNonRoot"] is True
            security = template["spec"]["containers"][0]["securityContext"]
            assert security["runAsUser"] == 20000
            assert security["allowPrivilegeEscalation"] is False
            assert resource["spec"]["selector"]["matchLabels"].items() <= template["metadata"]["labels"].items()
        if resource["kind"] == "Ingress":
            assert resource["spec"]["tls"] == [{"secretName": "context-tls", "hosts": ["context.example.com"]}]


@pytest.mark.parametrize(
    "values",
    [
        {"ingress": {"tls": "context-tls"}},
        {"ingress": {"tls": [{"hosts": ["context.example.com"]}]}},
        {"ingress": {"tls": [{"secretName": "context-tls", "hosts": "context.example.com"}]}},
        {"podAnnotations": {"prometheus.io/scrape": True}},
        {"commonLabels": {"app.kubernetes.io/component": "custom"}},
        {"podSecurityContext": {"runAsUser": "random"}},
        {"securityContext": {"allowPrivilegeEscalation": "false"}},
    ],
)
def test_invalid_operational_overrides_are_rejected(tmp_path, values):
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values))
    assert render(values=path).returncode != 0
