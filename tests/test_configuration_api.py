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

"""Exercise the managed configuration contract through real Server lifespans."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from powercontext.builtin.runtime.composition import BuiltinConfigurationError
from powercontext.server.configuration import server_settings_context
from powercontext.server.factory import create_server_app


def _env(root: Path):
    return {
        "POWERCONTEXT_SERVER_DATABASE_URL": f"sqlite+aiosqlite:///{root}/pc.db",
        "POWERCONTEXT_SERVER_AUTH_ENABLED": "true",
        "POWERCONTEXT_SERVER_AUTH_TOKEN": "local-test",
        "POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS": "8",
    }


def test_authenticated_edits_survive_a_real_restart_with_stale_environment(tmp_path):
    env = _env(tmp_path)
    with server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings:
        app = create_server_app(settings=settings)
        with TestClient(app) as client:
            assert client.get("/v1/config").status_code == 401
            client.headers["Authorization"] = "Bearer local-test"
            result = client.get("/v1/config")
            assert result.status_code == 200, result.text[:300]
            assert len(result.json()["items"]) == 123
            assert "local-test" not in result.text
            assert client.get("/v1/config?name=memory_max_workers").json()["items"][0]["value"] == 8
            batch = [{"name": "logging_level", "value": "DEBUG"}, {"name": "memory_max_workers", "value": 4}]
            saved = client.put("/v1/config", json={"items": batch})
            assert saved.status_code == 200, saved.text[:200]
            assert (
                client.get("/v1/config?name=logging_level&config_id=default").json()["items"][0]["pending_restart"]
                is True
            )
            for name, value in [
                ("database_kind", "sqlite"),
                ("generation_headers", {"key": "hidden-value"}),
                ("generation_base_url", "https://user:hidden-value@invalid.test/"),
            ]:
                failed = client.put(
                    "/v1/config",
                    json={"items": [{"name": "memory_max_workers", "value": 2}, {"name": name, "value": value}]},
                )
                assert failed.status_code in {400, 422}
                assert "hidden-value" not in failed.text
    env["POWERCONTEXT_SERVER_RUNTIME_MEMORY_MAX_WORKERS"] = "0"
    env["POWERCONTEXT_SERVER_LOGGING_LEVEL"] = "invalid"
    with server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings:
        assert settings.runtime.memory_max_workers == 4
        assert settings.logging.level == "DEBUG"
        with TestClient(create_server_app(settings=settings), headers={"Authorization": "Bearer local-test"}) as client:
            assert (
                client.get("/v1/config?name=logging_level&config_id=default").json()["items"][0]["pending_restart"]
                is False
            )


def test_explicit_processing_families_cannot_lose_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    env = {
        **_env(tmp_path),
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES": '["memory"]',
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai:gpt-4.1-mini",
    }
    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers={"Authorization": "Bearer local-test"}) as client,
    ):
        result = client.put("/v1/config", json={"items": [{"name": "generation_model", "value": None}]})
        assert result.status_code in {400, 422}
        assert client.get("/v1/config?name=generation_model").json()["items"][0]["value"] == "openai:gpt-4.1-mini"


@pytest.mark.parametrize(
    "model_settings,status", [('{"temperature":0,"max_tokens":512}', 422), ('{"max_tokens":512}', 200)]
)
def test_claude_cli_switch_checks_deployed_settings_before_saving(tmp_path, monkeypatch, model_settings, status):
    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    env = {
        **_env(tmp_path),
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES": '["memory"]',
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:9/v1",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS": model_settings,
    }
    batch = [{"name": "generation_model", "value": "claude-cli:sonnet"}, {"name": "generation_base_url", "value": None}]
    headers = {"Authorization": "Bearer local-test"}

    def read(client):
        items = client.get("/v1/config").json()["items"]
        return {
            item["name"]: (item["value"], item["revision"])
            for item in items
            if item["name"] in {"generation_model", "generation_base_url"}
        }

    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers=headers) as client,
    ):
        before = read(client)
        assert client.put("/v1/config", json={"items": batch}).status_code == status
        if status == 422:
            assert read(client) == before

    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers=headers) as client,
    ):
        if status == 422:
            assert read(client) == before
        else:
            revision = before["generation_model"][1] + 1
            assert read(client) == {
                "generation_model": ("claude-cli:sonnet", revision),
                "generation_base_url": (None, revision),
            }


def test_invalid_claude_cli_settings_do_not_initialize_configuration(tmp_path, monkeypatch):
    env = {
        **_env(tmp_path),
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES": '["memory"]',
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "claude-cli:sonnet",
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS": '{"temperature":0}',
    }
    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        pytest.raises(BuiltinConfigurationError, match="Claude CLI accepts"),
        TestClient(create_server_app(settings=settings)),
    ):
        pytest.fail("Incompatible Claude CLI settings were accepted")

    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    env["POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL"] = "openai-chat:gpt-4.1-mini"
    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers={"Authorization": "Bearer local-test"}) as client,
    ):
        assert client.get("/v1/config?name=generation_model").json()["items"][0]["value"] == "openai-chat:gpt-4.1-mini"


def _topic_memory_env(root: Path, model: str):
    return {
        **_env(root),
        "POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_FAMILIES": '["topic-memory"]',
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": model,
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS": (
            '{"extra_body":{"chat_template_kwargs":{"enable_thinking":false}}}'
        ),
    }


def test_incompatible_topic_memory_model_does_not_initialize_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    env = _topic_memory_env(tmp_path, "openai-responses:gpt-4.1-mini")
    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        pytest.raises(BuiltinConfigurationError, match="Topic Memory workers"),
        TestClient(create_server_app(settings=settings)),
    ):
        pytest.fail("Incompatible Topic Memory settings were accepted")

    env = _topic_memory_env(tmp_path, "openai-chat:gpt-4.1-mini")
    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers={"Authorization": "Bearer local-test"}) as client,
    ):
        assert client.get("/v1/config?name=generation_model").json()["items"][0]["value"] == "openai-chat:gpt-4.1-mini"


def test_explicit_topic_memory_checks_model_changes_against_deployed_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    env = _topic_memory_env(tmp_path, "openai-chat:gpt-4.1-mini")
    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        TestClient(create_server_app(settings=settings), headers={"Authorization": "Bearer local-test"}) as client,
    ):
        change = {"name": "generation_model", "value": "openai-responses:gpt-4.1-mini"}
        result = client.put("/v1/config", json={"items": [change]})
        assert result.status_code == 422
        assert client.get("/v1/config?name=generation_model").json()["items"][0]["value"] == "openai-chat:gpt-4.1-mini"

        change["value"] = "openai-chat:gpt-4.1"
        assert client.put("/v1/config", json={"items": [change]}).status_code == 200
        assert client.get("/v1/config?name=generation_model").json()["items"][0]["value"] == "openai-chat:gpt-4.1"


def test_anonymous_management_requires_local_listener_and_local_peer(tmp_path):
    env = {k: v for k, v in _env(tmp_path).items() if "_AUTH_" not in k}
    with server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings:
        app = create_server_app(settings=settings)
        body = {"items": [{"name": "recall_fts_weight", "value": 2.0}]}
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 14000)) as client:
            assert client.put("/v1/config", json=body, headers={"Origin": "https://other.test"}).status_code == 403
            assert client.put("/v1/config", json=body).status_code == 200
        with TestClient(
            create_server_app(settings=settings), base_url="http://localhost", client=("192.0.2.1", 14000)
        ) as client:
            assert client.put("/v1/config", json=body).status_code == 403


def test_dashboard_uses_the_same_authorized_configuration_and_process_refresh(tmp_path):
    import time

    env = {**_env(tmp_path), "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true"}
    with server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings:
        app = create_server_app(settings=settings)
        with TestClient(app, headers={"Authorization": "Bearer local-test"}) as client:
            page = client.get("/dashboard/runtime")
            assert page.status_code == 200
            assert 'action="/dashboard/runtime/config"' in page.text
            assert "local-test" not in page.text
            item = {"name": "memory_max_workers", "config_id": "default", "value": "3"}
            assert client.post("/dashboard/runtime/config", data=item).status_code == 403
            saved = client.post(
                "/dashboard/runtime/config", data=item, headers={"Origin": "http://testserver"}, follow_redirects=False
            )
            assert saved.headers["location"].endswith("saved=1#parameters")
            assert client.get("/v1/config?name=memory_max_workers").json()["items"][0]["value"] == 3
            deadline = time.monotonic() + 12
            manager = app.state.managed_configuration.manager
            while time.monotonic() < deadline and manager.current.values["memory_max_workers"] != 3:
                time.sleep(0.05)
            assert manager.current.values["memory_max_workers"] == 3


def test_configuration_access_distinguishes_administration_and_observation(tmp_path):
    import hashlib
    import json

    identities = tmp_path / "identities.json"
    identities.write_text(
        json.dumps({
            "identities": [
                {
                    "credential_id": name,
                    "token_digest": hashlib.sha256(("test-" + name).encode()).hexdigest(),
                    "subject": {"type": "service", "id": name},
                }
                for name in ("owner", "observer", "admin", "other")
            ]
        })
    )
    identities.chmod(0o600)
    env = {k: v for k, v in _env(tmp_path).items() if "_AUTH_" not in k}
    env.update({
        "POWERCONTEXT_SERVER_ACCESS_MODE": "enforced",
        "POWERCONTEXT_SERVER_AUTH_IDENTITIES_FILE": str(identities),
        "POWERCONTEXT_SERVER_AUTH_ADMINISTRATORS": '["service:owner"]',
    })
    with (
        server_settings_context(environment=env, data_dir=tmp_path, managed=True) as settings,
        TestClient(create_server_app(settings=settings)) as client,
    ):
        client.headers["Authorization"] = "Bearer test-owner"
        for name in ("admin", "observer"):
            binding = client.post(
                "/v1/access/bindings/create",
                json={
                    "subject": {"type": "service", "id": name},
                    "resource": {"type": "server", "deployment_id": settings.access.deployment_id},
                    "role": "server." + name,
                    "idempotency_key": "grant-" + name,
                },
            )
            assert binding.is_success, binding.text[:250]
        query = "/v1/config?name=logging_level&config_id=default"
        batch = {"items": [{"name": "logging_level", "value": "DEBUG"}]}
        client.headers["Authorization"] = "Bearer test-admin"
        assert client.put("/v1/config", json=batch).status_code == 200
        assert "pending_restart" not in client.get(query).json()["items"][0]
        restricted = ("experience_auto_approve_scopes", "skill_auto_approve_scopes")
        approvals = {"items": [{"name": name, "value": ["private-scope"]} for name in restricted]}
        assert client.put("/v1/config", json=approvals).status_code == 200
        for name in restricted:
            assert client.get(f"/v1/config?name={name}").json()["items"][0]["value"] == ["private-scope"]
        client.headers["Authorization"] = "Bearer test-observer"
        for url in ("/v1/config", "/v1/config?section=runtime"):
            response = client.get(url)
            assert response.is_success
            assert "private-scope" not in response.text
            assert {item["name"] for item in response.json()["items"]}.isdisjoint(restricted)
        for name in restricted:
            assert client.get(f"/v1/config?name={name}").json()["items"] == []
        assert client.put("/v1/config", json=approvals).status_code == 403
        assert client.get(query).json()["items"][0]["pending_restart"] is True
        assert client.put("/v1/config", json=batch).status_code == 403
        client.headers["Authorization"] = "Bearer test-other"
        assert client.get(query).status_code == 403
        assert client.put("/v1/config", json=batch).status_code == 403
