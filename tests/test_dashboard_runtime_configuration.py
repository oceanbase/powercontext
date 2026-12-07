# Copyright (c) 2026 OceanBase.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Display loaded safe settings without reloading deployment files or exposing secrets."""

import re
from secrets import token_urlsafe
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.test_dashboard import dashboard as dashboard


def test_runtime_page_reports_loaded_settings_and_ignores_later_environment_changes(tmp_path, monkeypatch):
    token = token_urlsafe(24)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/runtime.db"),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
            runtime=RuntimeConfig(
                artifact_processing_role="all",
                dream_enabled=False,
                profile_schedule_enabled=False,
                profile_cron="15 3 * * *",
                profile_timezone="UTC",
                generation_concurrency=2,
                artifact_processing_max_workers=7,
                artifact_processing_worker_timeout_seconds=150,
            ),
        ),
    )
    with TestClient(app) as client:
        monkeypatch.setenv("POWERCONTEXT_SERVER_RUNTIME_PROFILE_CRON", "0 9 * * *")
        client.headers["Authorization"] = f"Bearer {token}"
        page = client.get("/dashboard/runtime", params={"lang": "en"})
        assert page.status_code == 200, page.text
        config = page.text.split('aria-labelledby="runtime-configuration-heading"', 1)[1]
        assert "15 3 * * *" in config and "Daily at 03:15" in config and "0 9 * * *" not in config
        assert "API and background processing" in config
        html_match = re.search(r'<tr data-runtime-config="dream">(.*?)</tr>', config, re.S)
        assert html_match is not None
        dream = html_match[1]
        assert "Disabled" in dream and "On demand" in dream
        assert "Generation concurrency limit" in config and "<dd>2</dd>" in config
        assert "<dd>7</dd>" in config and "150 seconds" in config
        assert token not in page.text and str(tmp_path) not in page.text
        client.headers.pop("Authorization")
        denied = client.get("/dashboard/runtime")
        assert denied.status_code == 401 and "runtime-configuration-heading" not in denied.text


def test_runtime_without_loaded_configuration_does_not_invent_defaults(dashboard, monkeypatch):
    monkeypatch.delattr(dashboard.app.state, "dashboard_runtime_configuration")
    page = dashboard.get("/dashboard/runtime", params={"lang": "en"})
    assert page.status_code == 200
    assert "This service instance did not provide runtime configuration." in page.text
    assert 'data-runtime-config="dream"' not in page.text
    assert "Process is responding" in page.text


def test_runtime_page_formats_configured_intervals_without_claiming_live_execution(dashboard, monkeypatch):
    from powercontext.builtin.runtime.config import BuiltinConfig
    from powercontext.server.dashboard.runtime import runtime_configuration

    settings = BuiltinConfig(
        runtime=RuntimeConfig(
            memory_schedule_seconds=60,
            topic_memory_schedule_seconds=300,
            experience_schedule_seconds=900,
            profile_schedule_enabled=True,
            profile_cron="0 2 * * *",
            profile_timezone="Asia/Shanghai",
        )
    )
    monkeypatch.setattr(dashboard.app.state, "dashboard_runtime_configuration", runtime_configuration(settings))
    page = dashboard.get("/dashboard/runtime", params={"lang": "en"})
    assert page.status_code == 200
    for family, interval in [
        ("memory", "Every 1 minute"),
        ("topic-memory", "Every 5 minutes"),
        ("experience", "Every 15 minutes"),
    ]:
        html_match = re.search(r'<tr data-runtime-config="' + family + r'">(.*?)</tr>', page.text, re.S)
        assert html_match is not None
        row = html_match[1]
        assert "Enabled" in row and interval in row
    assert "Daily at 02:00" in page.text and "Asia/Shanghai" in page.text
    assert "An enabled setting does not mean a task is running." in page.text


def test_runtime_processing_is_unknown_for_api_and_standby() -> None:
    from powercontext.server.dashboard.runtime import processing_status

    assert processing_status({"role": "api"}, None) == {"reason": "api", "families": []}
    supervisor = SimpleNamespace(
        family_status={
            "memory": {
                "status": "standby",
                "supervisor_role": "standby",
                "leader": 0,
                "supervisor_alive": 1,
                "observed_pending_scopes": 12,
                "blocked_wait": 3,
            }
        }
    )

    status = processing_status({"role": "background"}, SimpleNamespace(artifact_processing_supervisor=supervisor))

    assert status["reason"] == "standby"
    assert status["families"][0]["pending"] is None
    assert status["families"][0]["blocked"] is None


def test_runtime_processing_uses_retained_counts_without_recheck_semantics() -> None:
    from powercontext.server.dashboard.runtime import processing_status

    supervisor = SimpleNamespace(
        family_status={
            "skill": {
                "status": "leader",
                "supervisor_role": "leader",
                "leader": 1,
                "supervisor_alive": 1,
                "observed_pending_scopes": 7,
                "blocked_wait": 2,
                "used_workers": 3,
                "max_workers": 5,
                "completed": 11,
                "last_success_at": "2026-12-05T01:02:03+00:00",
            }
        }
    )

    status = processing_status({"role": "all"}, SimpleNamespace(artifact_processing_supervisor=supervisor))

    assert status["reason"] is None
    assert status["families"] == [
        {
            "family": "skill",
            "state": "leader",
            "known": True,
            "pending": 7,
            "blocked": 2,
            "used_workers": 3,
            "max_workers": 5,
            "completed": 11,
            "last_success_at": "2026-12-05T01:02:03+00:00",
        }
    ]


def test_runtime_dependencies_keep_attention_visible_and_fold_expected_states() -> None:
    from powercontext.server.dashboard.runtime import dependency_groups

    attention, expected = dependency_groups({
        "database": "ready",
        "inference.generation": "unavailable",
        "inference.rerank": "unobserved",
        "access_mode": "scope_optional",
    })

    assert attention == [("inference.generation", "unavailable"), ("inference.rerank", "unobserved")]
    assert expected == [("database", "ready")]


def test_runtime_page_renders_passive_processing_and_collapses_configuration(dashboard, monkeypatch):
    from powercontext.builtin.runtime.config import BuiltinConfig
    from powercontext.server.dashboard.runtime import runtime_configuration

    monkeypatch.setattr(
        dashboard.app.state,
        "dashboard_runtime_configuration",
        runtime_configuration(BuiltinConfig()),
    )
    supervisor = SimpleNamespace(
        family_status={
            "memory": {
                "status": "leader",
                "supervisor_role": "leader",
                "leader": 1,
                "supervisor_alive": 1,
                "observed_pending_scopes": 7,
                "blocked_wait": 2,
                "used_workers": 3,
                "max_workers": 5,
                "completed": 11,
            }
        }
    )
    monkeypatch.setattr(
        dashboard.app.state,
        "application",
        SimpleNamespace(artifact_processing_supervisor=supervisor),
    )

    page = dashboard.get("/dashboard/runtime", params={"lang": "en"})

    assert page.status_code == 200
    row = re.search(r'<tr data-runtime-family="memory">(.*?)</tr>', page.text, re.S)
    assert row is not None
    assert ">7</td>" in row.group(1) and ">2</td>" in row.group(1) and "3 / 5" in row.group(1)
    assert ">11</td>" in row.group(1)
    assert '<details class="card mt-3" aria-labelledby="runtime-configuration-heading">' in page.text
