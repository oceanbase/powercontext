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

import asyncio
import json
import os
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Self
from unittest.mock import Mock

import pytest
from click import unstyle
from pydantic import ValidationError
from typer.testing import CliRunner

import powercontext.client.cli as client_cli
from powercontext.builtin.persistence.bootstrap import DatabaseAccessError, DatabaseCreationError, creation_statement
from powercontext.builtin.persistence.seekdb import LegacySeekDBDatabaseError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.cli.app import create_cli
from powercontext.cli.code import app as code_app
from powercontext.client import ServerResponseError
from powercontext.client.receiver_service import ReceiverServiceInstallation
from powercontext.client.settings import ClientSettings
from powercontext.client.skill_receiver import ReceiverSyncResult, RemoteSkillReceiverConfig
from powercontext.http import (
    ArtifactPage,
    ArtifactReference,
    CandidateHistory,
    EnrollRemoteSkillTargetRequest,
    ExperienceArtifact,
    ExperienceProposal,
    ExternalSkillImportMode,
    GeneratedCandidateResponse,
    GeneratedCandidateStatus,
    GenerateExperienceRequest,
    GenerateSkillRequest,
    GetExperienceRequest,
    GetSkillRequest,
    GetStatsRequest,
    HealthResponse,
    ImportExternalSkillRequest,
    ListArtifactsRequest,
    ListRemoteSkillTargetsRequest,
    ListRemoteSkillTargetsResponse,
    PublishRemoteSkillRequest,
    ReadinessResponse,
    RemoteAgentKind,
    RemoteSkillPublication,
    RemoteSkillTarget,
    RemoteSkillTargetCredential,
    ReviseCandidateRequest,
    RevokeRemoteSkillTargetRequest,
    ScopedStats,
    SkillArtifact,
    SkillGenerationOrigin,
    SkillProposal,
    SkillValidationItem,
    UnpublishRemoteSkillRequest,
)
from powercontext.server.cli import app as server_app
from powercontext.server.identity import open_server_identity_repository


def _empty_inventory() -> dict[str, object]:
    return {
        "sources": {"total": 0, "memory_processed": 0, "memory_pending": 0},
        "artifacts": {"total": 0, "by_family": []},
        "candidates": {"total": 0, "pending": 0, "approved": 0, "rejected": 0, "by_family": []},
        "memory": {"entries": {"total": 0, "active": 0, "inactive": 0, "by_kind": []}},
    }


def _stats_response() -> ScopedStats:
    inventory = _empty_inventory()
    usage = {
        "period": {
            "preset": "today",
            "start_date": "2026-08-04",
            "end_date": "2026-08-04",
            "timezone": "UTC",
        },
        "totals": {
            "generation": {"requests": 0, "input_tokens": 0, "output_tokens": 0},
            "embedding": {"requests": 0, "input_tokens": 0, "output_tokens": 0},
        },
        "by_purpose": [],
        "daily": [
            {
                "date": "2026-08-04",
                "generation": {"requests": 0, "input_tokens": 0, "output_tokens": 0},
                "embedding": {"requests": 0, "input_tokens": 0, "output_tokens": 0},
                "by_purpose": [],
            }
        ],
    }
    recall = {
        "period": {
            "preset": "today",
            "start_date": "2026-08-04",
            "end_date": "2026-08-04",
            "timezone": "UTC",
        },
        "estimator": {"estimator_id": "character:weighted", "version": "1"},
        "totals": {
            "preparations": 3,
            "ready_preparations": 2,
            "comparable_preparations": 1,
            "baseline_tokens": 100,
            "recalled_tokens": 40,
            "token_reduction": 60,
        },
        "daily": [
            {
                "date": "2026-08-04",
                "preparations": 3,
                "ready_preparations": 2,
                "comparable_preparations": 1,
                "baseline_tokens": 100,
                "recalled_tokens": 40,
                "token_reduction": 60,
            }
        ],
    }
    recurrence = {
        "selected": 0,
        "recurred": 0,
        "avoided": 0,
        "unknown": 0,
        "unlinked_handoff_citations": 0,
        "needing_review": 0,
        "top_revisions": [],
    }
    return ScopedStats.model_validate({
        "selection": {"mode": "exact", "scope_ids": ["project"]},
        "scope_ids": ["project"],
        "as_of": "2026-08-04T12:00:00Z",
        "inventory": inventory,
        "usage": usage,
        "recall": recall,
        "by_scope": [
            {
                "scope_id": "project",
                "inventory": inventory,
                "usage": usage,
                "recall": recall,
                "recurrence": recurrence,
            }
        ],
    })


@pytest.mark.parametrize(
    "arguments",
    [
        ["-h"],
        ["--help"],
        ["experience", "--help"],
        ["skill", "--help"],
        ["external-skill", "--help"],
    ],
)
def test_cli_help_exits_successfully(arguments: list[str]) -> None:
    cli = create_cli([server_app])

    result = CliRunner().invoke(cli, arguments)

    assert result.exit_code == 0


def test_skill_cli_exposes_the_target_based_export_command() -> None:
    cli = create_cli([])
    runner = CliRunner()

    skill_help = runner.invoke(cli, ["skill", "--help"])
    export_help = runner.invoke(cli, ["skill", "export", "--help"])

    assert skill_help.exit_code == 0
    assert "export" in unstyle(skill_help.output)
    assert export_help.exit_code == 0
    export_help_text = unstyle(export_help.output)
    assert "--target" in export_help_text
    assert "codex" in export_help_text


def test_skill_cli_exposes_complete_remote_distribution_commands() -> None:
    runner = CliRunner()
    result = runner.invoke(create_cli([]), ["skill", "--help"])
    enrollment_help = runner.invoke(create_cli([]), ["skill", "remote-enroll", "--help"])

    assert result.exit_code == 0
    assert enrollment_help.exit_code == 0
    help_text = unstyle(result.output)
    assert all(
        command in help_text
        for command in (
            "remote-status",
            "remote-target-create",
            "remote-target-rename",
            "remote-target-revoke",
            "remote-enroll",
            "remote-publish",
            "remote-service-install",
            "remote-service-uninstall",
            "remote-unpublish",
            "remote-sync",
            "remote-watch",
        )
    )
    assert "--install-service" in unstyle(enrollment_help.output)
    assert "--allow-insecure-http" in unstyle(enrollment_help.output)


def test_remote_service_install_uses_enrolled_receiver_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_file = tmp_path / "remote-skill-target.json"
    config = Mock(target_id="codex-a")
    unit = ReceiverServiceInstallation(
        unit_name="powercontext-skill-receiver-codex-a.service",
        unit_path=tmp_path / "powercontext-skill-receiver-codex-a.service",
    )
    received: list[tuple[Path, object, float]] = []
    monkeypatch.setattr(client_cli, "_read_receiver_config", lambda path: config if path == config_file else None)
    monkeypatch.setattr(
        client_cli,
        "install_systemd_user_service",
        lambda path, value, *, interval_seconds: received.append((path, value, interval_seconds)) or unit,
    )

    result = CliRunner().invoke(
        create_cli([]),
        ["skill", "remote-service-install", "--config-file", str(config_file), "--interval", "3"],
    )

    assert result.exit_code == 0
    assert received == [(config_file, config, 3)]
    assert unit.unit_name in result.output


def test_remote_enroll_can_install_automatic_service_in_one_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enrolled = RemoteSkillTargetCredential(
        scope_id="project",
        target_id="codex-a",
        agent_kind=RemoteAgentKind.CODEX,
        credential="pct_target.super-secret-target-value",
    )
    unit = ReceiverServiceInstallation(
        unit_name="powercontext-skill-receiver-codex-a.service",
        unit_path=tmp_path / "powercontext-skill-receiver-codex-a.service",
    )
    installed: list[tuple[Path, RemoteSkillReceiverConfig, float]] = []
    enrollment_requests: list[EnrollRemoteSkillTargetRequest] = []

    class EnrollmentClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def enroll_remote_skill_target(
            self,
            request: EnrollRemoteSkillTargetRequest,
        ) -> RemoteSkillTargetCredential:
            enrollment_requests.append(request)
            return enrolled

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: EnrollmentClient())
    monkeypatch.setattr(client_cli.socket, "gethostname", lambda: "build-host-01")
    monkeypatch.setattr(
        client_cli,
        "install_systemd_user_service",
        lambda path, config, *, interval_seconds: installed.append((path, config, interval_seconds)) or unit,
    )
    workspace = tmp_path / "project"

    result = CliRunner().invoke(
        create_cli([]),
        [
            "--server-url",
            "http://127.0.0.1:8765",
            "skill",
            "remote-enroll",
            "--workspace",
            str(workspace),
            "--enrollment-code",
            "e" * 32,
            "--install-service",
            "--watch-interval",
            "3",
        ],
    )

    config_file = workspace / ".powercontext/remote-skill-target.json"
    assert result.exit_code == 0
    assert config_file.is_file()
    if os.name != "nt":
        assert config_file.stat().st_mode & 0o777 == 0o600
    assert len(installed) == 1
    assert installed[0][0] == config_file
    assert installed[0][1].target_id == enrolled.target_id
    assert installed[0][2] == 3
    assert len(enrollment_requests) == 1
    assert enrollment_requests[0].machine_hostname == "build-host-01"
    assert enrollment_requests[0].workspace_name == "project"
    assert unit.unit_name in result.output


def test_remote_enroll_requires_and_persists_explicit_cleartext_http_permission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enrolled = RemoteSkillTargetCredential(
        scope_id="project",
        target_id="codex-a",
        agent_kind=RemoteAgentKind.CODEX,
        credential="pct_target.super-secret-target-value",
    )
    enrollment_calls = 0
    client_options: list[dict[str, object]] = []

    class EnrollmentClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def enroll_remote_skill_target(self, _request: object) -> RemoteSkillTargetCredential:
            nonlocal enrollment_calls
            enrollment_calls += 1
            return enrolled

    def enrollment_client(*_args: object, **kwargs: object) -> EnrollmentClient:
        client_options.append(kwargs)
        return EnrollmentClient()

    monkeypatch.setattr(client_cli, "PowerContextClient", enrollment_client)
    runner = CliRunner()
    workspace = tmp_path / "project"
    arguments = [
        "--server-url",
        "http://11.162.218.22:8765",
        "skill",
        "remote-enroll",
        "--workspace",
        str(workspace),
        "--enrollment-code",
        "e" * 32,
    ]

    rejected = runner.invoke(create_cli([]), arguments)

    assert rejected.exit_code == 2
    assert "requires HTTPS" in rejected.output
    assert enrollment_calls == 0

    accepted = runner.invoke(create_cli([]), [*arguments, "--allow-insecure-http"])

    config = json.loads((workspace / ".powercontext/remote-skill-target.json").read_text(encoding="utf-8"))
    assert accepted.exit_code == 0
    assert enrollment_calls == 1
    assert client_options == [{"timeout": 10.0, "allow_insecure_http": True}]
    assert config["allow_insecure_http"] is True
    assert "WARNING" in accepted.output


def test_remote_enroll_does_not_consume_code_when_credential_destination_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enrollment_calls = 0

    class EnrollmentClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def enroll_remote_skill_target(self, _request: object) -> None:
            nonlocal enrollment_calls
            enrollment_calls += 1

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: EnrollmentClient())
    workspace = tmp_path / "project"
    destination = workspace / ".powercontext/remote-skill-target.json"
    destination.parent.mkdir(parents=True)
    destination.write_text("existing credential\n", encoding="utf-8")

    result = CliRunner().invoke(
        create_cli([]),
        [
            "--server-url",
            "http://127.0.0.1:8765",
            "skill",
            "remote-enroll",
            "--workspace",
            str(workspace),
            "--enrollment-code",
            "e" * 32,
        ],
    )

    assert result.exit_code == 2
    assert enrollment_calls == 0
    assert destination.read_text(encoding="utf-8") == "existing credential\n"


@pytest.mark.parametrize(
    ("arguments", "sync_result", "expected_output"),
    (
        (
            ["skill", "remote-sync"],
            ReceiverSyncResult(requested=1, succeeded=0, failed=1, receipt_pending=0),
            "0 succeeded, 1 failed",
        ),
        (
            ["--json", "skill", "remote-sync"],
            ReceiverSyncResult(requested=1, succeeded=1, failed=0, receipt_pending=1),
            '"receipt_pending": 1',
        ),
        (
            ["skill", "remote-sync"],
            ReceiverSyncResult(requested=0, succeeded=0, failed=0, receipt_pending=1),
            "1 Receipts pending (0 actions)",
        ),
    ),
)
def test_remote_sync_exits_nonzero_when_convergence_is_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    sync_result: ReceiverSyncResult,
    expected_output: str,
) -> None:
    class IncompleteReceiver:
        def __init__(self, _config: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def sync(self) -> ReceiverSyncResult:
            return sync_result

    monkeypatch.setattr(client_cli, "_read_receiver_config", lambda _path: Mock())
    monkeypatch.setattr(client_cli, "RemoteSkillReceiver", IncompleteReceiver)

    result = CliRunner().invoke(create_cli([]), arguments)

    assert result.exit_code == 1
    assert expected_output in result.output


def test_remote_distribution_cli_resolves_cas_generations_and_prints_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = RemoteSkillTarget.model_validate({
        "scope_id": "project",
        "target_id": "codex-a",
        "display_name": "Hangzhou build machine",
        "agent_kind": "codex",
        "installation_scope": "project",
        "delivery_mode": "agent_pull",
        "installation_id": "workspace-a",
        "state": "active",
        "receiver_version": "0.1.0",
        "environment_fingerprint": None,
        "machine_hostname": "build-host-01",
        "workspace_name": "powercontext",
        "last_seen_at": "2026-08-24T12:00:00Z",
        "generation": 3,
    })
    publication = RemoteSkillPublication.model_validate({
        "scope_id": "project",
        "target_id": "codex-a",
        "artifact_id": "release-check",
        "desired_state": "published",
        "desired_revision": 1,
        "desired_tree_digest": "a" * 64,
        "observed_revision": 1,
        "observed_tree_digest": "a" * 64,
        "observed_generation": 7,
        "state": "current",
        "last_error_code": None,
        "observed_at": "2026-08-24T12:00:00Z",
        "generation": 7,
    })
    status = ListRemoteSkillTargetsResponse.model_validate({
        "targets": [
            {
                "target": target,
                "publications": [
                    publication,
                    {
                        **publication.model_dump(mode="json"),
                        "artifact_id": "pending-check",
                        "observed_revision": None,
                        "observed_tree_digest": None,
                        "observed_generation": None,
                        "state": "pending",
                        "observed_at": None,
                    },
                ],
            }
        ]
    })
    received: list[object] = []

    class RemoteAdminClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def list_remote_skill_targets(
            self,
            request: ListRemoteSkillTargetsRequest,
        ) -> ListRemoteSkillTargetsResponse:
            received.append(request)
            return status

        async def publish_remote_skill(self, request: PublishRemoteSkillRequest) -> RemoteSkillPublication:
            received.append(request)
            return RemoteSkillPublication.model_validate({
                **publication.model_dump(mode="json"),
                "desired_revision": 2,
                "state": "pending",
                "generation": 8,
            })

        async def unpublish_remote_skill(self, request: UnpublishRemoteSkillRequest) -> RemoteSkillPublication:
            received.append(request)
            return RemoteSkillPublication.model_validate({
                **publication.model_dump(mode="json"),
                "desired_state": "unpublished",
                "state": "pending",
                "generation": 8,
            })

        async def revoke_remote_skill_target(self, request: RevokeRemoteSkillTargetRequest) -> RemoteSkillTarget:
            received.append(request)
            return RemoteSkillTarget.model_validate({
                **target.model_dump(mode="json"),
                "state": "revoked",
                "generation": 4,
            })

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: RemoteAdminClient())
    cli = create_cli([])
    runner = CliRunner()

    shown = runner.invoke(cli, ["skill", "remote-status", "--scope-id", "project"])
    published = runner.invoke(
        cli,
        [
            "skill",
            "remote-publish",
            "--scope-id",
            "project",
            "--target-id",
            "codex-a",
            "--revision",
            "2",
            "release-check",
        ],
    )
    unpublished = runner.invoke(
        cli,
        [
            "skill",
            "remote-unpublish",
            "--scope-id",
            "project",
            "--target-id",
            "codex-a",
            "release-check",
        ],
    )
    revoked = runner.invoke(
        cli,
        ["skill", "remote-target-revoke", "--scope-id", "project", "codex-a"],
    )

    assert all(result.exit_code == 0 for result in (shown, published, unpublished, revoked))
    assert "release-check: desired=published revision 1, observed=revision 1, state=current" in shown.output
    assert "pending-check: desired=published revision 1, observed=not reported, state=pending" in shown.output
    publish_request = next(item for item in received if isinstance(item, PublishRemoteSkillRequest))
    assert publish_request.artifact == ArtifactReference(family="skill", artifact_id="release-check", revision=2)
    assert publish_request.expected_generation == 7
    unpublish_request = next(item for item in received if isinstance(item, UnpublishRemoteSkillRequest))
    assert unpublish_request.expected_generation == 7
    revoke_request = next(item for item in received if isinstance(item, RevokeRemoteSkillTargetRequest))
    assert revoke_request.expected_generation == 3
    assert "next remote-sync" in published.output
    assert "state=revoked" in revoked.output


def test_cli_version_reports_the_installed_distribution() -> None:
    installed_version = CliRunner().invoke(create_cli([]), ["--version"])

    assert installed_version.exit_code == 0
    assert installed_version.output == f"{version('powercontext')}\n"


def test_cli_exposes_installed_role_commands() -> None:
    result = CliRunner().invoke(create_cli(), ["--help"])

    assert result.exit_code == 0
    assert all(command in result.output for command in ("capabilities", "candidate", "stats", "service", "server"))
    assert "builtin" not in result.output
    assert "client" not in result.output


@pytest.mark.parametrize("command", ["status", "index", "sync", "query", "clear"])
def test_code_cli_reports_explicit_legacy_database_required(tmp_path, monkeypatch, command) -> None:
    def refuse_implicit_database(_config, _database):
        raise LegacySeekDBDatabaseError(tmp_path / "seekdb")

    monkeypatch.setattr("powercontext.cli.code.open_code_service", refuse_implicit_database)
    arguments = ["code", command, "--scope", "configured-scope"]
    if command == "query":
        arguments.extend(["--request-file", str(tmp_path / "request.json")])

    result = CliRunner().invoke(create_cli([code_app]), arguments)

    assert result.exit_code == 2
    assert result.stdout == ""
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "explicit_database_required"
    assert "POWERCONTEXT_SERVER_DATABASE_DATABASE=test" in payload["error"]["message"]
    assert "database='powercontext'" in payload["error"]["message"]
    assert isinstance(result.exception, SystemExit)


@pytest.mark.parametrize("error_type", [DatabaseAccessError, DatabaseCreationError])
@pytest.mark.parametrize(
    ("command", "operation", "options"),
    [
        ("processing-migrate", "_processing_maintenance", ["--action", "plan"]),
        ("atomic-memory-migrate", "_atomic_memory_maintenance", ["--action", "verify"]),
        ("identity-reset", "_reset_server_identity", ["--maintenance-confirmed"]),
        ("atomic-memory-rebuild-projection", "_atomic_memory_maintenance", ["--maintenance-confirmed"]),
    ],
)
def test_server_maintenance_reports_database_permission_guidance(
    tmp_path, monkeypatch, error_type, command, operation, options
):
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path))

    async def refuse_database(*_args, **_kwargs):
        raise error_type("team_context", creation_statement("team_context"))

    monkeypatch.setattr(f"powercontext.server.cli.{operation}", refuse_database)

    result = CliRunner().invoke(create_cli([server_app]), ["server", command, *options], terminal_width=240)

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "team_context" in result.stderr
    assert "administrator" in result.stderr
    assert creation_statement("team_context") in result.stderr
    assert "No fallback database was selected" in result.stderr
    assert "Traceback" not in result.output
    assert isinstance(result.exception, SystemExit)


def test_server_identity_reset_reports_explicit_legacy_database_required(tmp_path, monkeypatch) -> None:
    async def refuse_implicit_database(_settings) -> str:
        raise LegacySeekDBDatabaseError(tmp_path / "seekdb")

    monkeypatch.setattr("powercontext.server.cli._reset_server_identity", refuse_implicit_database)

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "identity-reset", "--maintenance-confirmed"],
        terminal_width=240,
    )

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "POWERCONTEXT_SERVER_DATABASE_DATABASE=test" in result.stderr
    assert "database='powercontext'" in result.stderr
    assert "Traceback" not in result.output
    assert isinstance(result.exception, SystemExit)


def test_cli_without_distribution_metadata_keeps_core_commands(monkeypatch) -> None:
    monkeypatch.setattr("powercontext.cli.app.requires", Mock(side_effect=PackageNotFoundError("powercontext")))
    cli = create_cli()
    result = CliRunner().invoke(cli, ["--help"])

    assert result.exit_code == 0
    assert all(command in result.output for command in ("capabilities", "candidate", "stats", "setup", "doctor"))
    for command in ("code", "server", "service"):
        missing = CliRunner().invoke(cli, [command, "--help"])
        assert missing.exit_code == 2
        assert f"No such command '{command}'" in missing.output


@pytest.mark.parametrize(
    ("name", "value", "missing"),
    [
        ("setup", "powercontext.cli.system:setup_app", "click"),
        ("doctor", "powercontext.cli.system:doctor_app", "click"),
        ("server", "powercontext.server.cli:app", "missing_server_dependency"),
        ("custom", "third_party.commands:app", "missing_plugin_dependency"),
    ],
)
def test_cli_reports_broken_command_providers(monkeypatch, name: str, value: str, missing: str) -> None:
    error = ModuleNotFoundError(f"No module named {missing!r}", name=missing)
    provider = SimpleNamespace(name=name, value=value, load=Mock(side_effect=error))
    monkeypatch.setattr("powercontext.cli.app.entry_points", lambda **_kwargs: [provider])

    with pytest.raises(
        RuntimeError, match=f"Cannot load CLI command provider '{name}': missing module '{missing}'"
    ) as exc:
        create_cli()
    assert exc.value.__cause__ is error


def test_server_password_reset_rejects_insecure_remote_urls_even_with_plaintext_consent(tmp_path) -> None:
    environment = tmp_path / "server.env"
    environment.write_text(
        "POWERCONTEXT_SERVER_ACCESS_MODE=enforced\n"
        "POWERCONTEXT_SERVER_AUTH_TOKEN=example-operator-secret\n"
        "POWERCONTEXT_SERVER_ALLOW_INSECURE_HTTP=true\n"
        "POWERCONTEXT_SERVER_PUBLIC_URL=http://deployment.example.test\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        create_cli([server_app]), ["server", "password-reset", "local-account", "--env-file", str(environment)]
    )
    assert result.exit_code == 2
    assert "HTTPS" in result.output
    assert "example-operator-secret" not in result.output


def test_server_identity_reset_requires_offline_confirmation_and_rotates(tmp_path) -> None:
    database = tmp_path / "runtime.db"
    environment = tmp_path / "server.env"
    environment.write_text(
        f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{database.as_posix()}\n", encoding="utf-8"
    )
    cli = create_cli([server_app])

    refused = CliRunner().invoke(cli, ["server", "identity-reset", "--env-file", str(environment)])
    assert refused.exit_code == 2
    assert not database.exists()

    first = CliRunner().invoke(
        cli,
        ["server", "identity-reset", "--env-file", str(environment), "--maintenance-confirmed"],
    )
    second = CliRunner().invoke(
        cli,
        ["server", "identity-reset", "--env-file", str(environment), "--maintenance-confirmed"],
    )

    assert first.exit_code == second.exit_code == 0
    assert first.output.strip() != second.output.strip()

    async def readback() -> str:
        async with open_server_identity_repository(SQLiteConfig(url=f"sqlite+aiosqlite:///{database}")) as repository:
            return await repository.load_or_create()

    assert asyncio.run(readback()) == second.output.strip()


@pytest.mark.parametrize(
    "url",
    [
        "sqlite+aiosqlite:///:memory:",
        "sqlite+aiosqlite:///file:deployment?mode=memory&cache=shared&uri=1",
        "sqlite+aiosqlite:///file:?uri=true",
        "sqlite+aiosqlite:///file:?cache=shared&uri=true",
        "sqlite+aiosqlite:///file:%00tail?uri=true",
        "sqlite+aiosqlite:///file:deployment?mode=memory%2500tail&uri=true",
        "sqlite+aiosqlite:///file:deployment?vfs=memdb&uri=true",
    ],
)
def test_server_identity_reset_rejects_nonpersistent_sqlite(tmp_path, url: str) -> None:
    environment = tmp_path / "server.env"
    environment.write_text(f"POWERCONTEXT_SERVER_DATABASE_URL={url}\n")

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "identity-reset", "--env-file", str(environment), "--maintenance-confirmed"],
    )

    assert result.exit_code == 2
    assert "identity reset requires a persistent database" in result.output


@pytest.mark.parametrize("dependency", ["fastapi", "fastmcp", "uvicorn"])
@pytest.mark.parametrize("installed", [None, "0.0.0"])
def test_cli_requires_the_complete_server_role(monkeypatch, dependency, installed) -> None:
    def distribution_version(name):
        if name == dependency:
            if installed is None:
                raise PackageNotFoundError(name)
            return installed
        return version(name)

    monkeypatch.setattr("powercontext.cli.app.version", distribution_version)
    cli = create_cli()
    help_result = CliRunner().invoke(cli, ["--help"])

    assert help_result.exit_code == 0
    assert all(command in help_result.output for command in ("capabilities", "candidate", "stats"))
    for command in ("server", "service"):
        result = CliRunner().invoke(cli, [command, "--help"])
        assert result.exit_code == 2
        assert f"No such command '{command}'" in result.output


def test_client_settings_load_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://memory.example/api/")
    monkeypatch.setenv("POWERCONTEXT_CLIENT_TIMEOUT", "3.5")

    settings = ClientSettings()

    assert settings.server_url == "https://memory.example/api"
    assert settings.timeout == 3.5
    assert ClientSettings(server_url="https://override.example/").server_url == "https://override.example"


def test_client_settings_reject_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "not-a-url")
    monkeypatch.setenv("POWERCONTEXT_CLIENT_TIMEOUT", "0")

    with pytest.raises(ValidationError):
        ClientSettings()


@pytest.mark.parametrize(
    ("environment", "arguments", "expected_host", "expected_port"),
    [
        (
            {"POWERCONTEXT_SERVER_HTTP_PORT": "8123"},
            ["--host", "192.0.2.1"],
            "192.0.2.1",
            8123,
        ),
        (
            {"POWERCONTEXT_SERVER_HTTP_HOST": "192.0.2.2"},
            ["--port", "8124"],
            "192.0.2.2",
            8124,
        ),
    ],
)
def test_server_command_layers_partial_cli_overrides_over_environment_settings(
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
    arguments: list[str],
    expected_host: str,
    expected_port: int,
) -> None:
    run_server = Mock()
    tracing = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)
    monkeypatch.setenv("POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK", "true")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", *arguments],
    )

    assert result.exit_code == 0
    run_server.assert_called_once()
    assert run_server.call_args.kwargs["host"] == expected_host
    assert run_server.call_args.kwargs["port"] == expected_port
    tracing.shutdown.assert_called_once_with()


def test_server_command_layers_process_environment_over_env_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment = tmp_path / ".env"
    environment.write_text(
        "POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.2\nPOWERCONTEXT_SERVER_HTTP_PORT=8125\nOPENAI_API_KEY=file-secret\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_HOST", "192.0.2.20")
    monkeypatch.setenv("POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK", "true")
    monkeypatch.delenv("POWERCONTEXT_SERVER_HTTP_PORT", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "shell-secret")
    received_provider_keys: list[str | None] = []
    received_bindings: list[tuple[str, int]] = []

    def run_server(_application, *, host: str, port: int) -> None:
        received_provider_keys.append(os.environ.get("OPENAI_API_KEY"))
        received_bindings.append((host, port))

    tracing = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--env-file", str(environment)],
    )

    assert result.exit_code == 0
    assert received_provider_keys == ["shell-secret"]
    assert received_bindings == [("192.0.2.20", 8125)]
    assert os.environ["OPENAI_API_KEY"] == "shell-secret"
    assert "POWERCONTEXT_SERVER_HTTP_PORT" not in os.environ


def test_server_command_treats_server_environment_names_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment = tmp_path / "server.env"
    environment.write_text("powercontext_server_http_port=8999\n", encoding="utf-8")
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_PORT", "8123")
    received_ports: list[int] = []
    monkeypatch.setattr(
        "powercontext.server.cli._run_configured_server",
        lambda settings: received_ports.append(settings.http.port),
    )

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--env-file", str(environment)],
    )

    assert result.exit_code == 0
    assert received_ports == [8123]


def test_server_command_discovers_dotenv_in_current_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment = tmp_path / ".env"
    environment.write_text(
        "POWERCONTEXT_SERVER_HTTP_PORT=8126\nOPENAI_API_KEY=file-secret\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POWERCONTEXT_SERVER_HTTP_PORT", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    received: list[tuple[int, str | None]] = []

    def run_server(settings) -> None:
        received.append((settings.http.port, os.environ.get("OPENAI_API_KEY")))

    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run_server)

    result = CliRunner().invoke(create_cli([server_app]), ["server", "run"])

    assert result.exit_code == 0
    assert f"Loaded environment file: {environment}" in result.output
    assert received == [(8126, "file-secret")]
    assert "OPENAI_API_KEY" not in os.environ


def test_server_command_uses_discovered_models_for_inference_notice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment = tmp_path / ".env"
    environment.write_text(
        "\n".join((
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:test-generation",
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:test-embedding",
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=test-profile",
            "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=3",
            "OPENAI_API_KEY=test-key",
            "",
        )),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    for name in (
        "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID",
        "POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    tracing = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", Mock())
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)

    result = CliRunner().invoke(create_cli([server_app]), ["server", "run"])

    assert result.exit_code == 0
    assert f"Loaded environment file: {environment}" in result.output
    assert "Inference capability notice" not in result.output
    assert "OPENAI_API_KEY" not in os.environ


def test_server_command_explicit_env_file_replaces_default_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("POWERCONTEXT_SERVER_HTTP_PORT=8127\n", encoding="utf-8")
    selected = tmp_path / "selected.env"
    selected.write_text("POWERCONTEXT_SERVER_HTTP_PORT=8128\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POWERCONTEXT_SERVER_HTTP_PORT", raising=False)
    received_ports: list[int] = []
    monkeypatch.setattr(
        "powercontext.server.cli._run_configured_server",
        lambda settings: received_ports.append(settings.http.port),
    )

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--env-file", str(selected)],
    )

    assert result.exit_code == 0
    assert f"Loaded environment file: {selected}" in result.output
    assert received_ports == [8128]


def test_server_command_can_disable_default_dotenv_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment = tmp_path / ".env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_PORT=8129\nOPENAI_API_KEY=file-secret\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POWERCONTEXT_SERVER_HTTP_PORT", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    received: list[tuple[int, str | None]] = []

    def run_server(settings) -> None:
        received.append((settings.http.port, os.environ.get("OPENAI_API_KEY")))

    monkeypatch.setattr("powercontext.server.cli._run_configured_server", run_server)

    result = CliRunner().invoke(create_cli([server_app]), ["server", "run", "--no-env-file"])

    assert result.exit_code == 0
    assert "Loaded environment file:" not in result.output
    assert received == [(8000, None)]


def test_server_command_rejects_env_file_with_no_env_file(tmp_path: Path, _wide_error_panel: None) -> None:
    environment = tmp_path / "server.env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_PORT=8130\n", encoding="utf-8")

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--env-file", str(environment), "--no-env-file"],
    )

    assert result.exit_code == 2
    assert "cannot be combined with --env-file" in result.output


def test_server_command_keeps_process_values_missing_from_env_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment = tmp_path / ".env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_HOST=127.0.0.1\n", encoding="utf-8")
    monkeypatch.setenv("POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID", "stale-deployment")
    received_deployments: list[str] = []
    monkeypatch.setattr(
        "powercontext.server.cli._run_configured_server",
        lambda settings: received_deployments.append(settings.access.deployment_id),
    )

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--env-file", str(environment)],
    )

    assert result.exit_code == 0
    assert received_deployments == ["stale-deployment"]
    assert os.environ["POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID"] == "stale-deployment"


def test_server_command_reports_a_missing_env_file_without_starting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_server = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--env-file", str(tmp_path / "missing.env")],
    )

    assert result.exit_code == 2
    assert "Invalid value for --env-file" in (result.output + result.stderr)
    run_server.assert_not_called()


def test_server_command_does_not_relabel_runtime_oserror_as_env_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "powercontext.server.cli._run_configured_server",
        Mock(side_effect=OSError("simulated runtime startup failure")),
    )

    result = CliRunner().invoke(create_cli([server_app]), ["server", "run"])

    assert result.exit_code == 1
    assert isinstance(result.exception, OSError)
    assert "Invalid value for --env-file" not in (result.output + result.stderr)


def test_server_command_restores_environment_after_runtime_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = tmp_path / "server.env"
    environment.write_text("POWERCONTEXT_SERVER_HTTP_PORT=8123\nOPENAI_API_KEY=file-secret\n", encoding="utf-8")
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_PORT", "9000")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    received_ports: list[int] = []

    def fail_after_configuration(settings) -> None:
        received_ports.append(settings.http.port)
        assert os.environ["OPENAI_API_KEY"] == "file-secret"
        raise OSError("simulated runtime startup failure")  # noqa: TRY003

    monkeypatch.setattr("powercontext.server.cli._run_configured_server", fail_after_configuration)

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--env-file", str(environment)],
    )

    assert result.exit_code == 1
    assert received_ports == [9000]
    assert os.environ["POWERCONTEXT_SERVER_HTTP_PORT"] == "9000"
    assert "OPENAI_API_KEY" not in os.environ


@pytest.fixture
def _wide_error_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Render typer's rich error panel wide enough that asserted tokens are never wrapped.

    Under GitHub Actions typer forces ``force_terminal=True``; combined with the runner's
    ``TERM=dumb`` that pins rich's console to 80 columns and ignores ``COLUMNS`` (the dumb-terminal
    branch returns before honouring it), which hyphen-breaks ``--host`` and force-splits the long
    opt-in env var. Neutralise the forced terminal so the captured pipe reads as non-terminal (hence
    non-dumb) and set an explicit width, so the panel stays on wide lines in any environment.
    """

    monkeypatch.setattr("typer.rich_utils.FORCE_TERMINAL", None)
    monkeypatch.setattr("typer.rich_utils.MAX_WIDTH", 10_000)


def test_server_command_rejects_an_unauthenticated_non_loopback_host_override(
    monkeypatch: pytest.MonkeyPatch,
    _wide_error_panel: None,
) -> None:
    run_server = Mock()
    tracing = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)
    monkeypatch.delenv("POWERCONTEXT_SERVER_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("POWERCONTEXT_SERVER_AUTH_TOKEN", raising=False)

    result = CliRunner().invoke(
        create_cli([server_app]),
        # --no-env-file: a repo-root .env must not supply the credentials this guard rejects.
        ["server", "run", "--host", "0.0.0.0", "--no-env-file"],  # noqa: S104 - exercises the non-loopback guard.
    )

    assert result.exit_code == 2  # typer.BadParameter, not an unhandled traceback.
    run_server.assert_not_called()
    # The operator gets the actionable opt-in lever (the full env var), not pydantic's internal dump.
    assert "--host" in result.output
    assert "POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true" in result.output
    assert "pydantic" not in result.output


def test_server_command_reports_a_friendly_error_when_auth_lacks_a_token(
    monkeypatch: pytest.MonkeyPatch,
    _wide_error_panel: None,
) -> None:
    run_server = Mock()
    tracing = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)
    monkeypatch.setenv("POWERCONTEXT_SERVER_ACCESS_MODE", "enforced")
    monkeypatch.delenv("POWERCONTEXT_SERVER_AUTH_TOKEN", raising=False)

    # --no-env-file: a repo-root .env must not supply the token this guard rejects.
    result = CliRunner().invoke(create_cli([server_app]), ["server", "run", "--no-env-file"])

    assert result.exit_code == 2  # typer.BadParameter, not an unhandled traceback.
    run_server.assert_not_called()
    # The operator gets the concrete token / disable levers, not pydantic's internal dump.
    assert "POWERCONTEXT_SERVER_AUTH_TOKEN" in result.output
    assert "POWERCONTEXT_SERVER_ACCESS_MODE=disabled" in result.output
    assert "pydantic" not in result.output


def test_server_command_lets_a_loopback_override_repair_an_unsafe_environment_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The bind policy must validate the address we actually bind, not the environment value alone: a
    # safe ``--host 127.0.0.1`` has to repair an unsafe POWERCONTEXT_SERVER_HTTP_HOST=0.0.0.0.
    run_server = Mock()
    tracing = Mock()
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)
    monkeypatch.setenv("POWERCONTEXT_SERVER_HTTP_HOST", "0.0.0.0")  # noqa: S104 - unsafe env value the CLI repairs.

    result = CliRunner().invoke(
        create_cli([server_app]),
        ["server", "run", "--host", "127.0.0.1"],
    )

    assert result.exit_code == 0
    run_server.assert_called_once()
    assert run_server.call_args.kwargs["host"] == "127.0.0.1"


def test_server_command_does_not_load_client_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    run_server = Mock()
    tracing = Mock()
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "not-a-url")
    monkeypatch.setenv("POWERCONTEXT_SERVER_ACCESS_MODE", "disabled")
    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: tracing)

    result = CliRunner().invoke(create_cli([server_app]), ["server", "run", "--no-env-file"])

    assert result.exit_code == 0
    assert "Inference capability notice" in result.stdout
    assert "可能影响部分制品功能" in result.stdout
    assert "https://powercontext.oceanbase.io/en/docs/reference/configuration/" in result.stdout


@pytest.mark.parametrize(
    ("env_file_body", "expected"),
    [
        ("", "1"),
        ("OPENBLAS_NUM_THREADS=4\n", "4"),
        ("OMP_NUM_THREADS=4\n", "unset"),
    ],
)
def test_server_run_applies_openblas_default_after_loading_env_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_file_body: str,
    expected: str,
) -> None:
    import os

    for name in ("OPENBLAS_NUM_THREADS", "OPENBLAS_DEFAULT_NUM_THREADS", "GOTO_NUM_THREADS", "OMP_NUM_THREADS"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / "server.env"
    env_file.write_text(f"POWERCONTEXT_SERVER_ACCESS_MODE=disabled\n{env_file_body}", encoding="utf-8")
    observed: list[str] = []

    def run_server(*_args, **_kwargs) -> None:
        observed.append(os.environ.get("OPENBLAS_NUM_THREADS", "unset"))

    monkeypatch.setattr("powercontext.server.cli._run_server", run_server)
    monkeypatch.setattr("powercontext.server.logging.configure_server_logging", lambda _config, **_kwargs: None)
    monkeypatch.setattr("powercontext.server.tracing.configure_server_tracing", lambda _config, **_kwargs: Mock())

    result = CliRunner().invoke(create_cli([server_app]), ["server", "run", "--env-file", str(env_file)])

    assert result.exit_code == 0, result.output
    assert observed == [expected]


def test_cli_reports_server_errors_with_request_context_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            return None

        async def get_readiness(self) -> ReadinessResponse:
            raise ServerResponseError(status_code=503, request_id="request-123")

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: FailingClient())

    result = CliRunner().invoke(create_cli([]), ["ready"])

    assert result.exit_code == 1
    assert result.output == "PowerContext Server returned HTTP 503 (request ID: request-123)\n"


def test_client_command_prints_human_readable_output_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    class HealthyClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            return None

        async def get_liveness(self) -> HealthResponse:
            return HealthResponse(status="ok")

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: HealthyClient())

    result = CliRunner().invoke(create_cli([]), ["live"])

    assert result.exit_code == 0
    assert result.output == "Status: ok\n"


def test_stats_command_builds_request_and_prints_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[GetStatsRequest] = []

    class StatsClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def get_stats(self, request: GetStatsRequest) -> ScopedStats:
            received.append(request)
            return _stats_response()

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: StatsClient())

    result = CliRunner().invoke(
        create_cli([]),
        ["stats", "--scope-id", "project", "--period", "today"],
    )

    assert result.exit_code == 0
    assert received[0].model_dump(mode="json") == {
        "selection": {"mode": "exact", "scope_ids": ["project"]},
        "period": "today",
        "include_processing": False,
    }
    assert "Sources: 0 total, 0 memory processed, 0 memory pending" in result.output
    assert "Generation: 0 requests, 0 input tokens, 0 output tokens" in result.output
    assert "Recall token estimator: character:weighted@1" in result.output
    assert (
        "Recall tokens: 3 preparations (2 ready, 1 comparable), 100 baseline, 40 recalled, 60 reduction"
        in result.output
    )


def test_client_generation_commands_build_requests_from_explicit_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[GenerateExperienceRequest | GenerateSkillRequest] = []

    class GeneratingClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def generate_experience(self, request: GenerateExperienceRequest) -> GeneratedCandidateResponse:
            received.append(request)
            return GeneratedCandidateResponse(status=GeneratedCandidateStatus.NO_OP, candidate=None)

        async def generate_skill(self, request: GenerateSkillRequest) -> GeneratedCandidateResponse:
            received.append(request)
            return GeneratedCandidateResponse(status=GeneratedCandidateStatus.NO_OP, candidate=None)

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: GeneratingClient())
    cli = create_cli([])

    experience_result = CliRunner().invoke(
        cli,
        [
            "--json",
            "experience",
            "generate",
            "--scope-id",
            "project",
            "--source-ref",
            "content/task-1",
            "--source-ref",
            "content/task-2",
            "--target",
            "experience/exp-1@2",
            "--reason",
            "incorporate the latest result",
        ],
    )
    skill_result = CliRunner().invoke(
        cli,
        [
            "--json",
            "skill",
            "generate",
            "--scope-id",
            "project",
            "--origin",
            "experience",
            "--artifact-ref",
            "experience/exp-2@1",
        ],
    )

    assert experience_result.exit_code == 0
    assert skill_result.exit_code == 0
    assert [type(request) for request in received] == [GenerateExperienceRequest, GenerateSkillRequest]
    experience = received[0]
    assert isinstance(experience, GenerateExperienceRequest)
    assert [(reference.name, reference.source_id) for reference in experience.source_refs] == [
        ("content", "task-1"),
        ("content", "task-2"),
    ]
    assert [reference.model_dump() for reference in experience.artifact_refs] == [
        {"family": "experience", "artifact_id": "exp-1", "revision": 2}
    ]
    assert experience.target == experience.artifact_refs[0]
    assert experience.reason == "incorporate the latest result"
    skill = received[1]
    assert isinstance(skill, GenerateSkillRequest)
    assert skill.origin is SkillGenerationOrigin.EXPERIENCE
    assert [reference.model_dump() for reference in skill.artifact_refs] == [
        {"family": "experience", "artifact_id": "exp-2", "revision": 1}
    ]


def _experience_page() -> ArtifactPage:
    return ArtifactPage.model_validate({
        "items": [
            {
                "scope_id": "project",
                "family": "experience",
                "artifact_id": "exp-1",
                "revision": 2,
                "sources": [],
                "artifacts": [],
                "content_digest": f"sha256:{'0' * 64}",
                "title": "Bound retries by an absolute deadline",
                "summary": "Host kill limits are not an internal timeout budget.",
            }
        ],
        "next_cursor": "cursor-2",
    })


def _experience_artifact() -> ExperienceArtifact:
    return ExperienceArtifact(
        artifact=ArtifactReference(family="experience", artifact_id="exp-1", revision=2),
        content=ExperienceProposal(
            situation="A slow Server response outlived the host deadline.",
            action="Bound the internal HTTP budget below the host deadline.",
            outcome="The Stop hook exits inside the host deadline.",
            lesson="Derive internal timeouts from the host-enforced limit.",
        ),
        source_refs=[],
        artifact_refs=[],
    )


def test_experience_list_command_reads_current_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[tuple[str, str, ListArtifactsRequest]] = []

    class ListingClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def list_artifacts(self, scope_id: str, family: str, request: ListArtifactsRequest) -> ArtifactPage:
            received.append((scope_id, family, request))
            return _experience_page()

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: ListingClient())

    result = CliRunner().invoke(
        create_cli([]),
        ["experience", "list", "--scope-id", "project", "--cursor", "cursor-1", "--limit", "10"],
    )

    assert result.exit_code == 0
    assert received == [("project", "experience", ListArtifactsRequest(cursor="cursor-1", limit=10))]
    assert "exp-1@2  Bound retries by an absolute deadline" in result.output
    assert "Host kill limits are not an internal timeout budget." in result.output
    assert "Next cursor: cursor-2" in result.output


def test_experience_show_command_reads_one_exact_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[GetExperienceRequest] = []

    class ShowingClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def get_experience(self, request: GetExperienceRequest) -> ExperienceArtifact:
            received.append(request)
            return _experience_artifact()

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: ShowingClient())

    result = CliRunner().invoke(
        create_cli([]),
        ["--json", "experience", "show", "--scope-id", "project", "--revision", "2", "exp-1"],
    )

    assert result.exit_code == 0
    assert received == [
        GetExperienceRequest(
            scope_id="project",
            artifact=ArtifactReference(family="experience", artifact_id="exp-1", revision=2),
        )
    ]
    printed = json.loads(result.output)
    assert printed["artifact"] == {"family": "experience", "artifact_id": "exp-1", "revision": 2}
    assert printed["content"]["lesson"] == "Derive internal timeouts from the host-enforced limit."


def test_experience_cli_exposes_list_and_show_commands() -> None:
    result = CliRunner().invoke(create_cli([]), ["experience", "--help"])

    assert result.exit_code == 0
    help_text = unstyle(result.output)
    assert "list" in help_text
    assert "show" in help_text


def test_client_candidate_revision_commands_build_typed_proposals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[ReviseCandidateRequest] = []

    class RevisingClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def revise_candidate(
            self,
            request: ReviseCandidateRequest,
        ) -> GeneratedCandidateResponse:
            received.append(request)
            return GeneratedCandidateResponse(status=GeneratedCandidateStatus.NO_OP, candidate=None)

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: RevisingClient())
    instructions_file = tmp_path / "instructions.md"
    instructions_file.write_text("Run both backend acceptance scenarios.", encoding="utf-8")
    cli = create_cli([])

    experience_result = CliRunner().invoke(
        cli,
        [
            "candidate",
            "revise",
            "experience",
            "--scope-id",
            "project",
            "--expected-version",
            "1",
            "--situation",
            "Only one backend was tested.",
            "--action",
            "Run the same scenario on both backends.",
            "--outcome",
            "Both backends passed.",
            "--lesson",
            "Keep acceptance behavior backend-neutral.",
            "--source-ref",
            "content/task-1",
            "candidate-experience",
        ],
    )
    skill_result = CliRunner().invoke(
        cli,
        [
            "candidate",
            "revise",
            "skill",
            "--scope-id",
            "project",
            "--expected-version",
            "2",
            "--name",
            "backend-validation",
            "--description",
            "Validate storage backends consistently.",
            "--instructions-file",
            str(instructions_file),
            "--validation",
            "SQLite passes.",
            "--validation",
            "OceanBase passes.",
            "--target",
            "skill/backend-validation@1",
            "candidate-skill",
        ],
    )

    assert experience_result.exit_code == 0
    assert skill_result.exit_code == 0
    experience = received[0]
    assert isinstance(experience.proposal, ExperienceProposal)
    assert experience.proposal.lesson == "Keep acceptance behavior backend-neutral."
    skill = received[1]
    assert isinstance(skill.proposal, SkillProposal)
    assert skill.proposal.instructions == "Run both backend acceptance scenarios."
    assert [item.root for item in skill.proposal.validation] == ["SQLite passes.", "OceanBase passes."]
    assert skill.artifact_refs is not None
    assert skill.target == skill.artifact_refs[0]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            ["experience", "generate", "--scope-id", "project", "--source-ref", "task-1"],
            "expected TYPE/ID",
        ),
        (
            [
                "skill",
                "generate",
                "--scope-id",
                "project",
                "--origin",
                "source",
                "--artifact-ref",
                "experience/exp-1@1",
            ],
            "source origin requires only Source refs",
        ),
    ],
)
def test_client_generation_commands_reject_invalid_reference_options(
    arguments: list[str],
    message: str,
) -> None:
    result = CliRunner().invoke(create_cli([]), arguments)

    assert result.exit_code == 2
    assert message in result.output


def test_client_external_skill_import_preserves_exact_identity_and_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[ImportExternalSkillRequest] = []

    class ImportingClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def import_external_skill(self, request: ImportExternalSkillRequest) -> GeneratedCandidateResponse:
            received.append(request)
            return GeneratedCandidateResponse(status=GeneratedCandidateStatus.NO_OP, candidate=None)

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: ImportingClient())

    result = CliRunner().invoke(
        create_cli([]),
        [
            "external-skill",
            "import",
            "--scope-id",
            "project",
            "--fingerprint",
            "a" * 64,
            "--mode",
            "fork",
            "codex:project:repository/friendly-python",
        ],
    )

    assert result.exit_code == 0
    assert received[0].external_skill_id == "codex:project:repository/friendly-python"
    assert received[0].fingerprint == "a" * 64
    assert received[0].mode is ExternalSkillImportMode.FORK


def test_client_skill_export_uses_configured_authentication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received_tokens: list[str | None] = []

    class ExportingClient:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def get_skill(self, request: GetSkillRequest) -> SkillArtifact:
            return SkillArtifact(
                artifact=request.artifact,
                content=SkillProposal(
                    name="safe-skill",
                    description="Use for a bounded task.",
                    instructions="Perform the bounded task.",
                    validation=[SkillValidationItem("The expected result exists.")],
                ),
                source_refs=[],
                artifact_refs=[],
            )

    def client_factory(_server_url: str, *, token: str | None = None, **_kwargs: object) -> ExportingClient:
        received_tokens.append(token)
        return ExportingClient()

    monkeypatch.setenv("POWERCONTEXT_CLIENT_API_TOKEN", "secret-token")
    monkeypatch.setattr(client_cli, "PowerContextClient", client_factory)
    destination = tmp_path / "safe-skill"

    result = CliRunner().invoke(
        create_cli([]),
        [
            "skill",
            "export",
            "--target",
            "codex",
            "--scope-id",
            "project",
            "--revision",
            "1",
            "--destination",
            str(destination),
            "skill-123",
        ],
    )

    assert result.exit_code == 0
    assert received_tokens == ["secret-token"]
    assert "Exported skill-123@1 for codex" in result.output
    assert (destination / "SKILL.md").is_file()


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_candidate_history_cli_prints_returned_versions(monkeypatch, json_output, empty):
    history = CandidateHistory.model_validate({
        "versions": []
        if empty
        else [
            {
                "candidate_id": "candidate-history",
                "version": version,
                "candidate_kind": "artifact",
                "family": "experience",
                "status": "pending" if version == 1 else "rejected",
                "proposal": {
                    "situation": "Retry",
                    "action": "Check key",
                    "outcome": "No duplicate",
                    "lesson": f"Lesson {version}",
                },
                "source_refs": [],
                "artifact_refs": [],
                "target": None,
                "reason": "Review correction",
                "result_artifact": None,
                "decision_reason": None if version == 1 else "Insufficient evidence",
            }
            for version in (1, 2)
        ]
    })

    class HistoryClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get_candidate_history(self, request):
            assert request.scope_id == "project"
            assert request.candidate_id == "candidate-history"
            return history

    monkeypatch.setattr(client_cli, "PowerContextClient", lambda *_args, **_kwargs: HistoryClient())
    arguments = ["candidate", "history", "candidate-history", "--scope-id", "project"]
    result = CliRunner().invoke(create_cli([]), (["--json"] if json_output else []) + arguments)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == history.model_dump(mode="json")
