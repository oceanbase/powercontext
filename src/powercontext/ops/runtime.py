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

"""Fixed personal-service operations with explicit plans and durable outcomes."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import nullcontext, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy.exc import ArgumentError

from powercontext.env_file import environment_context
from powercontext.ops import protocol
from powercontext.ops.database_admission import admit_database, require_admitted
from powercontext.ops.local_policy import (
    _ambient_configuration_names,
    _configuration_summary,
    _local_settings,
    classify_database,
)
from powercontext.ops.model_configuration import (
    STAGING_FILENAME,
    apply_model_options,
    check_model_endpoint,
    clear_staged_capability,
    summarize_model_configuration,
)
from powercontext.ops.protocol import OpsError
from powercontext.ops.storage import OperationStore
from powercontext.service.controller import ServiceController, ServiceRollbackError
from powercontext.service.environment import (
    LoadedEnvironmentFile,
    load_protected_environment_file,
    protect_directory,
    read_protected_file,
    write_protected_file,
)
from powercontext.service.model import (
    DefinitionState,
    EnvironmentFileIdentity,
    RegistrationState,
    ServiceDefinition,
    ServiceError,
    ServiceTarget,
)
from powercontext.service.native_command import native_process_exited, observe_native_commands
from powercontext.transport import is_loopback_host

if TYPE_CHECKING:
    from powercontext.ops.installer import ManagedInstaller


@dataclass(frozen=True)
class TargetBinding:
    """Operator-owned identity, never selected by renderer request fields."""

    target_id: str
    python_executable: str
    package_version: str
    env_file: str
    configuration_owned: bool = False
    isolated_runtime: bool = False

    def __post_init__(self) -> None:
        protocol.identifier(self.target_id)
        if not Path(self.python_executable).is_absolute() or not Path(self.env_file).is_absolute():
            raise OpsError("target_invalid")
        if (
            not self.package_version
            or type(self.configuration_owned) is not bool
            or type(self.isolated_runtime) is not bool
        ):
            raise OpsError("target_invalid")

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if not self.isolated_runtime:
            payload.pop("isolated_runtime")
        return payload

    @classmethod
    def read(cls, path: Path) -> TargetBinding:
        value = protocol.decode(read_protected_file(path).content)
        optional = {"isolated_runtime"} if isinstance(value, dict) and "isolated_runtime" in value else set()
        payload = protocol.object_fields(
            value,
            {"format_version", "target_id", "python_executable", "package_version", "env_file", "configuration_owned"}
            | optional,
        )
        if type(payload["format_version"]) is not int or payload["format_version"] != 1:
            raise OpsError("target_unsupported")
        if not all(
            isinstance(payload[key], str) for key in ("target_id", "python_executable", "package_version", "env_file")
        ):
            raise OpsError("target_invalid")
        return cls(**{key: value for key, value in payload.items() if key != "format_version"})


class Ops:
    """One caller-authorized operation at a time, sharing native service locking.

    ``target`` and ``state_dir`` come from the trusted operator/distribution
    layer. The JSON request cannot supply executable, configuration, or state
    paths. An approval is meaningful only when the caller binds it to the plan
    shown to the user; this same-user process is not a privilege boundary.
    """

    def __init__(
        self,
        target: TargetBinding,
        state_dir: Path,
        *,
        controller: ServiceController | None = None,
        installer: ManagedInstaller | None = None,
    ) -> None:
        self.target = target
        self.installer = installer
        if installer is not None and (target != installer.target() or Path(state_dir) != installer.layout.state):
            raise OpsError("target_conflict")
        self.store = OperationStore(state_dir)
        self.controller = controller or ServiceController(
            target=ServiceTarget(
                target.python_executable, target.package_version, isolated_runtime=target.isolated_runtime
            ),
        )

    def handle(self, value: object, *, emit: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Validate a request, emit optional progress, and return one final message."""
        request_id = None
        try:
            request = protocol.server_request(value)
            request_id = request["request_id"]
            send = lambda message: emit(self._message(request_id, **message)) if emit else None
            result = self._dispatch(request, send)
            return self._message(request_id, **result)
        except OpsError as error:
            return self._message(
                request_id, outcome="rejected", error={"code": error.code}, recovery_actions=["inspect"]
            )
        except (OSError, ValueError, ServiceError, subprocess.SubprocessError, KeyError, TypeError):
            # Provider/configuration/native errors can contain secrets or paths.
            return self._message(
                request_id, outcome="rejected", error={"code": "inspection_failed"}, recovery_actions=["inspect"]
            )

    @staticmethod
    def _message(request_id: str | None, **fields: Any) -> dict[str, Any]:
        return {"protocol_version": 1, "request_id": request_id, "type": "result", **fields}

    def _dispatch(self, request: dict[str, Any], emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        action = request["action"]
        if action == "inspect":
            return {"outcome": "succeeded", "components": self.inspect()}
        if action == "config_validate":
            snapshot = self.controller.operation_snapshot()
            self._configuration(snapshot)
            return {"outcome": "succeeded", "components": {"configuration": "valid"}}
        if action == "model_status":
            return {"outcome": "succeeded", "models": self.model_status()}
        if action == "model_check":
            return {"outcome": "succeeded", "model_check": self.model_check(request)}
        if action == "preflight":
            return self._preflight_request(request)
        if action == "operation_status":
            return self._status(self._record(request["operation_id"]), observe=request.get("observe", True))
        if action == "cancel":
            record = self._record(request["operation_id"])
            attempt = record["attempts"][-1]
            if request["attempt"] != attempt["attempt"]:
                raise OpsError("attempt_conflict")
            if attempt["result"] is None:
                self.store.cancel(record["operation_id"], attempt["attempt"])
            return self._status(record)
        return self._apply(request, emit)

    def _preflight_request(self, request: dict[str, Any]) -> dict[str, Any]:
        if not request.get("setup"):
            return {"outcome": "succeeded", "plan": self.preflight(request["operation"], request["options"])}
        if request["operation"] != "install":
            raise OpsError("invalid_request")
        options = protocol.options("install", request["options"])
        if (previous := request.get("operation_id")) is not None:
            # An unrecorded approval must not hide an older interrupted operation.
            record = self._record(previous)
            attempt = record["attempts"][-1]
            result = attempt["result"]
            # Resume keeps the original port. A new plan can change it only before configuration.
            if (
                result is not None
                and result["outcome"] == "cancelled"
                and attempt["plan"]["operation"] == "install"
                and attempt["installation"]["configuration"] is None
                and "http_port" in options
                and options["http_port"] != attempt["plan"]["options"].get("http_port", 8000)
            ):
                return self._preflight_setup(options)
            if result is None or result["outcome"] != "succeeded":
                status = self._status(record, observe=False)
                return {"outcome": "succeeded", "previous": self._message(request["request_id"], **status)}
        return self._preflight_setup(options)

    def inspect(self) -> dict[str, Any]:
        status, snapshot = self.controller.inspect_operation()
        maintenance = snapshot["maintenance"]
        try:
            self._configuration(snapshot)
            configuration = "valid"
        except OpsError as error:
            configuration = "unknown" if error.code == "configuration_conflict" else "missing_or_invalid"
        except (OSError, ValueError):
            configuration = "missing_or_invalid"
        components: dict[str, Any] = {
            "support": status.support.value,
            "registration": status.registration.value,
            "definition": status.definition.value,
            "manager_ownership": status.manager_ownership.value,
            "manager": status.manager.value,
            "liveness": status.server_liveness.value,
            "readiness": "not_probed",
            "endpoint": status.endpoint,
            "maintenance": maintenance.get("phase") if isinstance(maintenance, dict) else None,
            "resources": "present" if Path(self.target.python_executable).is_file() else "missing_executable",
            "configuration": configuration,
        }
        if self.installer is not None:
            try:
                components.update(
                    self.installer.inspect(self, snapshot, configuration_known=configuration != "unknown")
                )
            except (OSError, ValueError, ServiceError, KeyError, TypeError):
                components["installation_observation"] = "unknown"
        return components

    def _configuration_path(self, snapshot: dict[str, Any]) -> Path:
        definition = snapshot["registration"].get("definition")
        environment = definition.get("env_file") if definition else None
        return Path(environment["path"] if environment else self.target.env_file)

    def _configuration(self, snapshot: dict[str, Any]) -> LoadedEnvironmentFile:
        path = self._configuration_path(snapshot)
        loaded = load_protected_environment_file(path)
        if (
            snapshot["registration"].get("definition") is None
            and snapshot["registration_removal"] is not None
            and snapshot["removed_configuration_id"] != loaded.identity.fingerprint()
        ):
            # A valid bootstrap file may predate the configuration that was actually in use.
            raise OpsError("configuration_conflict")
        from powercontext.server.configuration import ServerConfigurationError

        try:
            definition = snapshot["registration"].get("definition")
            root = Path(definition["data_dir"]) if definition and definition.get("data_dir") else None
            settings = _local_settings(loaded.values, data_dir=root)
            if settings.http.uds is not None or not is_loopback_host(settings.http.host):
                raise OpsError("configuration_invalid")
        except (ServerConfigurationError, ArgumentError) as error:
            raise OpsError("configuration_invalid") from error
        return loaded

    def _assert_target(self, snapshot: dict[str, Any], operation: str) -> None:
        registration = snapshot["registration"]
        loaded = snapshot["loaded"]
        if registration["state"] in {"invalid", "unknown"} or loaded["state"] in {"foreign", "unknown"}:
            raise OpsError("ownership_conflict")
        for definition in (registration.get("definition"), loaded.get("definition")):
            if definition is not None and (
                os.path.normcase(definition["python_executable"]) != os.path.normcase(self.target.python_executable)
                or definition["package_version"] != self.target.package_version
                or definition.get("isolated_runtime", False) != self.target.isolated_runtime
            ):
                raise OpsError("ownership_conflict")
        if (
            operation not in {"register", "remove_registration", "install", "repair"}
            and registration["state"] != "installed"
        ):
            raise OpsError("registration_missing")

    def _preflight_setup(self, options: dict[str, Any]) -> dict[str, Any]:
        if self.installer is None:
            raise OpsError("managed_installation_unavailable")
        status, snapshot = self.controller.inspect_operation()
        self._assert_target(snapshot, "install")
        if self.installer.has_installation(self, snapshot):
            if status.registration is not RegistrationState.INSTALLED:
                raise OpsError("registration_missing")
            if status.definition is DefinitionState.STALE:
                raise OpsError("ownership_conflict")
            if status.ok:
                return {"outcome": "succeeded", "connect": True}
            plan = self.preflight("start", {}, snapshot=snapshot)
        else:
            plan = self.preflight("install", options, snapshot=snapshot)
        return {"outcome": "succeeded", "plan": plan}

    def model_status(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = self.controller.operation_snapshot()
        values = self._configuration(snapshot).values
        definition = snapshot["registration"].get("definition")
        data_dir = Path(definition["data_dir"]) if isinstance(definition, dict) and definition.get("data_dir") else None
        summary = _configuration_summary(values, data_dir=data_dir)
        return summarize_model_configuration(values, data_dir=summary.data_dir, managed=True)

    def model_check(self, request: dict[str, Any]) -> dict[str, Any]:
        values: dict[str, str] | None = None
        if request.get("use_env_credential"):
            snapshot = self.controller.operation_snapshot()
            values = self._configuration(snapshot).values
        return check_model_endpoint(request, current_values=values)

    def _has_model_options(self, options: dict[str, Any]) -> bool:
        return bool(set(options) & protocol._CONFIG_APPLY_MODEL_OPTIONS)

    def _candidate_values(
        self,
        snapshot: dict[str, Any],
        options: dict[str, Any],
        *,
        secrets: dict[str, str] | None = None,
        placeholder_secrets: bool = False,
    ) -> dict[str, str]:
        values = self._configuration(snapshot).values
        for option, name in (
            ("http_port", "POWERCONTEXT_SERVER_HTTP_PORT"),
            ("dashboard_enabled", "POWERCONTEXT_SERVER_DASHBOARD_ENABLED"),
        ):
            if option in options:
                values = {key: value for key, value in values.items() if key.casefold() != name.casefold()}
                values[name] = str(options[option]).lower()
        if self._has_model_options(options):
            values = apply_model_options(
                values,
                options,
                secrets=secrets,
                placeholder_secrets=placeholder_secrets,
            )
        if placeholder_secrets:
            values = self._preflight_models(snapshot, values, options)
        with environment_context({}, clear=_ambient_configuration_names()):
            definition = snapshot["registration"].get("definition")
            root = Path(definition["data_dir"]) if definition and definition.get("data_dir") else None
            _local_settings(values, data_dir=root)
        return values

    def _preflight_models(
        self, snapshot: dict[str, Any], values: dict[str, str], options: dict[str, Any]
    ) -> dict[str, str]:
        """Project current managed models into the private, disposable admission input only."""
        from powercontext.server.configuration import server_settings_context

        current = self._configuration(snapshot).values
        definition = snapshot["registration"].get("definition")
        root = Path(definition["data_dir"]) if definition and definition.get("data_dir") else None
        summary = _configuration_summary(current, data_dir=root)
        if not summary.database_path.is_file():
            return values
        with server_settings_context(environment=current, data_dir=summary.data_dir, managed=True) as settings:
            models = settings.inference.model_dump(mode="json")
        candidate = dict(values)
        for purpose in ("generation", "rerank", "decision"):
            if purpose == "generation" and ("generation_model" in options or options.get("generation_clear")):
                continue
            for field in (f"{purpose}_model", f"{purpose}_base_url"):
                key = f"POWERCONTEXT_SERVER_INFERENCE_{field.upper()}"
                candidate = {name: v for name, v in candidate.items() if name.upper() != key}
                if models[field] is not None:
                    candidate[key] = models[field]
        return candidate

    def _admit_candidate_database(
        self,
        snapshot: dict[str, Any],
        candidate_values: dict[str, str],
        *,
        verified_resource: Callable[[dict[str, int]], None] | None = None,
    ):
        definition = snapshot["registration"].get("definition")
        data_dir = Path(definition["data_dir"]) if isinstance(definition, dict) and definition.get("data_dir") else None
        summary = _configuration_summary(candidate_values, data_dir=data_dir)
        observed = classify_database(summary, self.target.package_version)
        # Skip spawning the target admission process when the DB does not exist yet
        # (unless orphan migration markers are present or ManagedInstaller owns resources).
        if (
            self.installer is None
            and observed.classification == "new"
            and not (
                Path(f"{summary.database_path}.pc-migration-state").exists()
                or Path(f"{summary.database_path}.pc-migration-state").is_symlink()
                or Path(f"{summary.database_path}.pc-migration.lock").exists()
                or Path(f"{summary.database_path}.pc-migration.lock").is_symlink()
            )
        ):
            return observed
        with tempfile.TemporaryDirectory(prefix="pc-ops-candidate-") as temp_root:
            protected_root = protect_directory(Path(temp_root).resolve(), create=True)
            temp_env = protected_root / "candidate.env"
            content = "".join(
                f"{key}={shlex.quote(value)}\n" for key, value in sorted(candidate_values.items())
            ).encode("utf-8")
            write_protected_file(temp_env, content)
            temp_summary = _configuration_summary(
                candidate_values,
                data_dir=summary.data_dir,
                identity=read_protected_file(temp_env).identity,
            )
            if self.installer is not None:
                return self.installer.admit_start(
                    self, snapshot, configuration=temp_summary, verified_resource=verified_resource
                )
            database = admit_database(
                temp_summary,
                self.target.package_version,
                python_executable=Path(self.target.python_executable),
            )
            require_admitted(database)
            return database

    def _check_preflight_configuration(
        self,
        snapshot: dict[str, Any],
        operation: str,
        selected: dict[str, Any],
    ) -> tuple[dict[str, object] | None, dict[str, str] | None]:
        identity = None
        candidate_values: dict[str, str] | None = None
        if operation in {"register", "start", "restart", "config_apply"}:
            if self.installer is not None:
                self.installer.require_completed_installation(self)
            identity = asdict(self._configuration(snapshot).identity)
            if not Path(self.target.python_executable).is_file():
                raise OpsError("runtime_damaged")
        if operation == "config_apply":
            path = self._configuration_path(snapshot)
            revisions = self.store.directory / "configurations"
            if not self.target.configuration_owned or (path != Path(self.target.env_file) and path.parent != revisions):
                raise OpsError("configuration_not_owned")
            candidate_values = self._candidate_values(snapshot, selected, placeholder_secrets=True)
        return identity, candidate_values

    def _admit_preflight_database(
        self,
        snapshot: dict[str, Any],
        operation: str,
        selected: dict[str, Any],
        candidate_values: dict[str, str] | None,
        *,
        may_start: bool,
        verified_resource: Callable[[dict[str, int]], None] | None = None,
    ):
        has_model_changes = operation == "config_apply" and self._has_model_options(selected)
        if candidate_values is not None and (may_start or has_model_changes):
            if has_model_changes:
                # Candidate model settings must pass target DB admission before mutating,
                # surfacing #2618 / vector mismatches accurately while keeping previous state.
                return self._admit_candidate_database(snapshot, candidate_values, verified_resource=verified_resource)
            if self.installer is not None and may_start:
                return self.installer.admit_start(self, snapshot, verified_resource=verified_resource)
        elif self.installer is not None and may_start:
            return self.installer.admit_start(self, snapshot, verified_resource=verified_resource)
        return None

    def preflight(
        self,
        operation: object,
        options: object,
        *,
        snapshot: dict[str, Any] | None = None,
        verified_resource: Callable[[dict[str, int]], None] | None = None,
    ) -> dict[str, Any]:
        selected = protocol.options(operation, options)
        if snapshot is None:
            snapshot = self.controller.operation_snapshot()
        if operation in {"install", "repair"}:
            if self.installer is None:
                raise OpsError("managed_installation_unavailable")
            return self.installer.preflight(
                self, str(operation), selected, snapshot=snapshot, verified_resource=verified_resource
            )
        self._assert_target(snapshot, str(operation))
        identity, candidate_values = self._check_preflight_configuration(snapshot, str(operation), selected)
        if selected.get("start_on_login") is False and sys.platform != "win32":
            raise OpsError("option_unsupported")
        maintenance = snapshot["maintenance"]
        stopped = isinstance(maintenance, dict) and maintenance.get("phase") == "manual_stopped"
        may_start = operation in {"start", "restart"} or (operation == "register" and not stopped)
        if operation == "config_apply":
            switching = isinstance(maintenance, dict) and maintenance.get("phase") == "configuration_switching"
            may_start = (
                selected.get("restart", False) and snapshot["manager"] == "active" and not stopped and not switching
            )
        database = self._admit_preflight_database(
            snapshot,
            str(operation),
            selected,
            candidate_values,
            may_start=may_start,
            verified_resource=verified_resource,
        )
        result = {
            "protocol_version": 1,
            "target_id": self.target.target_id,
            "binding_id": protocol.digest(self.target.as_dict()),
            "operation": operation,
            "options": selected,
            "before": protocol.digest({
                "service": snapshot,
                "configuration": identity,
                **({"database": database.as_dict()} if database else {}),
            }),
            "effects": {"may_start": may_start, "preserves_data": True},
            "target_summary": self._target_summary(snapshot, str(operation), selected),
        }
        return {**result, "plan_id": protocol.digest(result)}

    def _target_summary(self, snapshot: dict[str, Any], operation: str, options: dict[str, Any]) -> dict[str, Any]:
        definition = snapshot["registration"].get("definition")
        login = options.get(
            "start_on_login", definition.get("start_on_login", True) if definition else sys.platform != "win32"
        )
        if operation == "register":
            definition = self.controller.preview_definition(
                env_file=self._configuration_path(snapshot), start_on_login=login
            ).as_dict()
        return {
            "python_executable": self.target.python_executable,
            "package_version": self.target.package_version,
            "env_file": str(self._configuration_path(snapshot)),
            "endpoint": definition.get("endpoint") if definition else None,
            "data_dir": definition.get("data_dir") if definition else None,
            "start_on_login": login,
        }

    def _record(self, operation_id: str) -> dict[str, Any]:
        record = self.store.operation(operation_id)
        if record is None:
            raise OpsError("operation_missing")
        if record.get("binding_id") != protocol.digest(self.target.as_dict()):
            raise OpsError("target_conflict")
        return record

    def _status(
        self, record: dict[str, Any], attempt: dict[str, Any] | None = None, *, observe: bool = True
    ) -> dict[str, Any]:
        current = attempt or record["attempts"][-1]
        result = current["result"]
        observation = None
        if observe:
            try:
                observation = self.inspect()
            except (OSError, ValueError, ServiceError, subprocess.SubprocessError, KeyError, TypeError):
                observation = {"state": "unknown", "error": {"code": "inspection_failed"}}
        try:
            cancel_requested = self.store.cancelled(record["operation_id"], current["attempt"])
        except (OSError, ValueError):
            cancel_requested = None
        executor = current.get("executor")
        executor_observation = "unknown"
        if executor is not None:
            with suppress(OSError, ValueError):
                executor_observation = "exited" if native_process_exited(executor["pid"]) else "not_confirmed_exited"
        execution_state = "finished" if result else "unknown"
        if not result and executor_observation == "exited":
            execution_state = "interrupted"
        recovery_actions = [] if result and result["outcome"] == "succeeded" else ["inspect", "preflight"]
        if result and (result.get("error") or {}).get("code") == "checkpoint_failed":
            recovery_actions = ["operation_status"]
        return {
            "operation_id": record["operation_id"],
            "attempt": current["attempt"],
            "phase": current["phase"],
            "executor": {"pid": executor["pid"] if executor else None, "observation": executor_observation},
            "execution_state": execution_state,
            "outcome": result["outcome"] if result else "pending",
            "cancel_requested": cancel_requested,
            "result": result,
            "observation": observation,
            "history": [
                {"attempt": item["attempt"], "outcome": item["result"]["outcome"] if item["result"] else None}
                for item in record["attempts"]
            ],
            "recovery_actions": recovery_actions,
        }

    def _duplicate(self, request: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any] | None:
        record = self.store.operation(request["operation_id"])
        if record is None:
            if request["action"] == "resume":
                raise OpsError("operation_missing")
            return None
        record = self._record(request["operation_id"])
        attempts = record["attempts"]
        if request["action"] == "apply":
            if attempts[0]["plan"]["plan_id"] != plan["plan_id"]:
                raise OpsError("operation_conflict")
            return self._status(record, observe=False)
        expected = request["expected_attempt"]
        if len(attempts) > expected:
            accepted = attempts[expected]
            if accepted["plan"]["plan_id"] != plan["plan_id"]:
                raise OpsError("operation_conflict")
            return self._status(record, accepted, observe=False)
        if len(attempts) != expected:
            raise OpsError("attempt_conflict")
        return None

    def _checkpoint_attempt(self, record: dict[str, Any], current: dict[str, Any]) -> dict[str, Any] | None:
        try:
            self.store.save(record)
            self.store.write("_latest.json", {"operation_id": record["operation_id"]})
        except (OSError, ValueError):
            # Acceptance can be durable even if its coordination pointer
            # could not be saved. Never label this an input rejection.
            outcome = "uncertain"
            recovery_actions = ["operation_status"]
            try:
                if self.store.operation(record["operation_id"]) is None:
                    outcome = "failed"
                    recovery_actions = ["preflight"]
            except (OSError, ValueError):
                pass
            return {
                "operation_id": record["operation_id"],
                "attempt": current["attempt"],
                "outcome": outcome,
                "error": {"code": "checkpoint_failed"},
                "recovery_actions": recovery_actions,
            }
        return None

    def _revalidate(self, plan: dict[str, Any]) -> None:
        verified_identity: dict[str, int] | None = None

        def remember_verified_identity(identity: dict[str, int]) -> None:
            nonlocal verified_identity
            verified_identity = identity

        if (
            self.preflight(
                plan["operation"],
                plan["options"],
                verified_resource=remember_verified_identity,
            )
            != plan
        ):
            raise OpsError("plan_stale")
        if self.installer is not None and verified_identity is not None:
            self.installer.record_verified_identity(self, verified_identity)

    def _apply(self, request: dict[str, Any], emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        plan = protocol.plan(request["plan"])
        protocol.authorize(request["authorization"], plan)
        secrets = request.get("secrets")
        if secrets is not None and (request["action"] != "apply" or plan["operation"] != "config_apply"):
            raise OpsError("invalid_request")
        if plan["binding_id"] != protocol.digest(self.target.as_dict()) or plan["target_id"] != self.target.target_id:
            raise OpsError("target_conflict")
        duplicate = self._duplicate(request, plan)
        if duplicate is not None:
            return duplicate
        managed = plan["operation"] in {"install", "repair"}
        with self.store.mutation(), nullcontext() if managed else self.controller.mutation(timeout=0):
            duplicate = self._duplicate(request, plan)
            if duplicate is not None:
                return duplicate
            record = self._new_attempt(request, plan)
            current = record["attempts"][-1]
            self._revalidate(plan)
            checkpoint_error = self._checkpoint_attempt(record, current)
            if checkpoint_error is not None:
                return checkpoint_error
            try:
                emit({"type": "accepted", "operation_id": record["operation_id"], "attempt": current["attempt"]})
            except (OSError, ValueError, ServiceError, subprocess.SubprocessError, KeyError, TypeError):
                current["result"] = {"outcome": "failed", "error": {"code": "progress_unavailable"}}
                try:
                    self.store.save(record)
                except (OSError, ValueError):
                    current["result"] = {"outcome": "uncertain", "error": {"code": "checkpoint_failed"}}
                return self._status(record, observe=False)
            self._execute(record, emit, secrets=secrets)
            return self._status(record, observe=False)

    def _new_attempt(self, request: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
        operation_id = request["operation_id"]
        recovery = None
        revision = None
        previous = None
        latest = self.store.read("_latest.json")
        latest_id = protocol.identifier(latest.get("operation_id")) if latest is not None else None
        latest_attempt = self._record(latest_id)["attempts"][-1]["attempt"] if latest_id is not None else None
        if request["action"] == "resume":
            record = self._record(operation_id)
            previous = record["attempts"][-1]
            self._require_native_settled(previous)
            if latest_id != operation_id and not (
                previous["phase"] == "accepted"
                and previous["result"] is None
                and "coordination_previous_operation_id" in previous
                and "coordination_previous_attempt" in previous
                and latest_id == previous["coordination_previous_operation_id"]
                and latest_attempt == previous["coordination_previous_attempt"]
            ):
                raise OpsError("operation_superseded")
            if previous["plan"]["operation"] != plan["operation"]:
                raise OpsError("operation_conflict")
            old_options = {key: value for key, value in previous["plan"]["options"].items() if key != "restart"}
            new_options = {key: value for key, value in plan["options"].items() if key != "restart"}
            if old_options != new_options or (
                plan["options"].get("restart", False) and not previous["plan"]["options"].get("restart", False)
            ):
                raise OpsError("operation_conflict")
            if previous["result"] is not None and previous["result"]["outcome"] == "succeeded":
                raise OpsError("operation_completed")
            if (
                plan["operation"] not in {"install", "repair"}
                and previous["phase"] == "executing"
                and (previous["result"] is None or previous["result"]["outcome"] == "uncertain")
            ):
                recovery = self._reconcile(previous, plan)
            revision = previous.get("configuration_revision")
            if len(record["attempts"]) >= 64:
                raise OpsError("attempt_limit")
        else:
            self._require_previous_settled(plan)
            record = {"operation_id": operation_id, "binding_id": plan["binding_id"], "attempts": []}
        record["attempts"].append({
            "attempt": len(record["attempts"]) + 1,
            "plan": plan,
            "phase": "accepted",
            "executor": {"pid": os.getpid()},
            "coordination_previous_operation_id": latest_id,
            "coordination_previous_attempt": latest_attempt,
            "result": None,
            "recovery": recovery,
        })
        if revision is not None:
            record["attempts"][-1]["configuration_revision"] = revision
        if plan["operation"] in {"install", "repair"}:
            if self.installer is None:
                raise OpsError("managed_installation_unavailable")
            record["attempts"][-1]["installation"] = self.installer.begin(self, previous, plan, operation_id)
        return record

    def _require_previous_settled(self, plan: dict[str, Any]) -> None:
        # Stopping/removing a proven owned registration remains available when
        # an earlier attempt needs investigation. Starting or switching never
        # bypasses an unresolved native mutation merely by changing request ID.
        latest = self.store.read("_latest.json")
        if latest is None:
            return
        record = self._record(protocol.identifier(latest.get("operation_id")))
        previous = record["attempts"][-1]
        self._require_native_settled(previous)
        if plan["operation"] in {"stop", "remove_registration"}:
            return
        if previous["phase"] == "executing" and (
            previous["result"] is None or previous["result"]["outcome"] == "uncertain"
        ):
            raise OpsError("outcome_uncertain")

    @staticmethod
    def _require_native_settled(attempt: dict[str, Any]) -> None:
        native = attempt.get("native_command")
        if native is None or native["phase"] in {"completed", "spawn_failed"}:
            return
        if native["phase"] == "dispatching":
            raise OpsError("outcome_uncertain")
        if not native_process_exited(native["pid"]):
            raise OpsError("operation_busy")

    def _reconcile(self, previous: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
        """Use exact native postconditions, never process death, to reconcile."""
        snapshot: dict[str, Any] = self.controller.operation_snapshot()
        operation = previous["plan"]["operation"]
        self._assert_target(snapshot, operation)
        maintenance = snapshot["maintenance"]
        phase = maintenance.get("phase") if isinstance(maintenance, dict) else None
        registration = snapshot["registration"]
        loaded = snapshot["loaded"]
        inactive = snapshot["manager"] in {"inactive", "failed"}
        if operation == "stop" and inactive and phase == "manual_stopped":
            self.controller.verify_stopped()
            return {"action": "completed"}
        if (
            operation == "remove_registration"
            and inactive
            and registration["state"] == "not_installed"
            and loaded["state"] == "not_loaded"
        ):
            return {"action": "completed"}
        if (
            operation in {"start", "register"}
            and snapshot["manager"] == "active"
            and phase is None
            and loaded["state"] == "owned"
            and loaded["definition"] == registration["definition"]
        ):
            if operation == "register":
                definition = registration["definition"]
                requested_login = previous["plan"]["target_summary"]["start_on_login"]
                environment = definition.get("env_file")
                if definition.get("start_on_login", True) != requested_login or environment is None:
                    raise OpsError("outcome_uncertain")
                if (
                    load_protected_environment_file(Path(environment["path"])).identity
                    != ServiceDefinition.from_dict(definition).env_file
                ):
                    raise OpsError("plan_stale")
            # The confirmed running target is only checked for readiness;
            # it is never registered or restarted again.
            return {"action": "verify_running"}
        if operation == "config_apply":
            return self._reconcile_configuration(previous, snapshot, allow_readiness=plan["effects"]["may_start"])
        # A released Python lock does not establish that a native child exited.
        # No known postcondition means no replay, especially for restart.
        raise OpsError("outcome_uncertain")

    def _reconcile_configuration(
        self, previous: dict[str, Any], snapshot: dict[str, Any], *, allow_readiness: bool
    ) -> dict[str, Any]:
        revision = previous.get("configuration_revision")
        if not isinstance(revision, dict):
            raise OpsError("outcome_uncertain")
        revision = cast(dict[str, Any], revision)
        path = Path(revision["path"])
        if path.parent != self.store.directory / "configurations":
            raise OpsError("record_invalid")
        revision_identity = EnvironmentFileIdentity(**revision["identity"])
        if read_protected_file(path).identity != revision_identity:
            raise OpsError("plan_stale")
        definition = snapshot["registration"].get("definition")
        environment = ServiceDefinition.from_dict(definition).env_file if definition else None
        maintenance = snapshot["maintenance"]
        phase = maintenance.get("phase") if isinstance(maintenance, dict) else None
        login_matches = (
            "start_on_login" not in previous["plan"]["options"]
            or definition.get("start_on_login", True) == previous["plan"]["options"]["start_on_login"]
        )
        if environment == revision_identity and login_matches:
            if phase == "manual_stopped":
                try:
                    self.controller.verify_stopped()
                except (OSError, ValueError, ServiceError) as error:
                    raise OpsError("outcome_uncertain") from error
                return {"action": "completed"}
            loaded = snapshot["loaded"]
            if (
                phase is None
                and snapshot["manager"] == "active"
                and loaded["state"] == "owned"
                and loaded["definition"] == definition
                and allow_readiness
            ):
                return {"action": "verify_running"}
        if phase == "configuration_switching":
            target = cast(dict[str, Any], maintenance).get("summary", {}).get("target_definition", {})
            if target and ServiceDefinition.from_dict(target).env_file == revision_identity:
                return {"action": "configuration_switch", "revision": revision}
        raise OpsError("outcome_uncertain")

    def _execute_service_mutation(
        self,
        record: dict[str, Any],
        current: dict[str, Any],
        emit: Callable[[dict[str, Any]], None],
        cancelled: Callable[[], bool],
        cancelled_at_boundary: Callable[[], bool],
        *,
        secrets: dict[str, str] | None,
    ) -> tuple[dict[str, Any], bool]:
        plan = current["plan"]
        operation_id = record["operation_id"]
        recovery = current.get("recovery")
        if plan["operation"] == "config_apply" and (not recovery or recovery["action"] == "configuration_switch"):
            current["configuration_revision"] = (
                recovery["revision"]
                if recovery and recovery["action"] == "configuration_switch"
                else self._prepare_configuration(plan, secrets=secrets)
            )
        current["phase"] = "executing"
        self.store.save(record)
        try:
            emit({
                "type": "progress",
                "operation_id": operation_id,
                "attempt": current["attempt"],
                "sequence": 1,
                "phase": "service",
            })
        except (OSError, ValueError, ServiceError, subprocess.SubprocessError, KeyError, TypeError):
            return {"outcome": "failed", "error": {"code": "progress_unavailable"}}, False
        if cancelled():
            return {"outcome": "cancelled", "components": self.inspect()}, False

        def native_checkpoint(value: dict[str, object]) -> None:
            current["native_command"] = value
            self.store.save(record)

        if recovery and recovery["action"] == "verify_running":
            self.controller.verify_running()
        elif not recovery or recovery["action"] != "completed":
            with observe_native_commands(native_checkpoint):
                self._mutate(
                    plan,
                    cancelled_at_boundary,
                    current.get("configuration_revision"),
                    recovering=bool(recovery),
                )
        components = self.inspect()
        if (
            plan["effects"]["may_start"]
            and components["manager"] == "active"
            and not cancelled()
            and (not recovery or recovery["action"] == "verify_running")
        ):
            components["readiness"] = "verified_during_operation"
        if plan["operation"] == "config_apply" and not cancelled() and self._has_model_options(plan["options"]):
            self._clear_applied_staging(plan["options"], current.get("configuration_revision"))
        return {"outcome": "succeeded", "components": components}, True

    def _record_execute_exception(
        self,
        current: dict[str, Any],
        plan: dict[str, Any],
        error: BaseException,
    ) -> None:
        if isinstance(error, ServiceRollbackError):
            if error.restored:
                current["phase"] = "finished"
                current["result"] = {
                    "outcome": "failed",
                    "components": self.inspect(),
                    "error": {"code": "activation_failed_restored"},
                    "recovery_actions": ["inspect", "preflight"],
                }
            else:
                current["result"] = self._failure(current)
            return
        if isinstance(error, OpsError):
            if error.code == "resource_cancelled" and plan["operation"] in {"install", "repair"}:
                current["result"] = {"outcome": "cancelled", "components": self.inspect()}
                current["phase"] = "finished"
            else:
                current["result"] = self._failure(current)
                current["result"]["error"] = {"code": error.code}
            return
        current["result"] = self._failure(current)

    def _execute(
        self,
        record: dict[str, Any],
        emit: Callable[[dict[str, Any]], None],
        *,
        secrets: dict[str, str] | None = None,
    ) -> None:
        current = record["attempts"][-1]
        plan = current["plan"]
        operation_id = record["operation_id"]
        cancelled = lambda: self.store.cancelled(operation_id, current["attempt"])
        configuration_cancelled = False

        def cancelled_at_mutation_boundary() -> bool:
            nonlocal configuration_cancelled
            requested = cancelled()
            # configure invokes this only before an otherwise permitted
            # start/readiness stage. A later marker cannot rewrite success.
            configuration_cancelled = configuration_cancelled or requested
            return requested

        try:
            if plan["operation"] in {"install", "repair"}:
                if self.installer is None:
                    raise OpsError("managed_installation_unavailable")  # noqa: TRY301
                current["result"] = self.installer.execute(self, record, emit)
            elif cancelled():
                current["result"] = {"outcome": "cancelled", "components": self.inspect()}
            else:
                result, check_cancel = self._execute_service_mutation(
                    record,
                    current,
                    emit,
                    cancelled,
                    cancelled_at_mutation_boundary,
                    secrets=secrets,
                )
                if check_cancel and configuration_cancelled:
                    result["outcome"] = "cancelled"
                current["result"] = result
            current["phase"] = "finished"
        except (
            OpsError,
            ServiceRollbackError,
            OSError,
            ValueError,
            ServiceError,
            subprocess.SubprocessError,
            KeyError,
            TypeError,
        ) as error:
            self._record_execute_exception(current, plan, error)
        try:
            self.store.save(record)
        except (OSError, ValueError):
            current["result"] = {"outcome": "uncertain", "error": {"code": "checkpoint_failed"}}
        outcome = current["result"]["outcome"] if isinstance(current.get("result"), dict) else None
        if (
            plan["operation"] == "config_apply"
            and current.get("phase") == "finished"
            and outcome in {"succeeded", "failed", "partial_failure", "cancelled"}
        ):
            self._prune_superseded_configurations()

    def _failure(self, current: dict[str, Any]) -> dict[str, Any]:
        outcome = "failed" if current["phase"] != "executing" else "uncertain"
        components = None
        try:
            components = self.inspect()
            if (
                current["phase"] == "executing"
                and components["registration"] == "installed"
                and components["manager"] == "inactive"
                and components["maintenance"] in {"manual_stopped", "start_failed"}
            ):
                self.controller.verify_stopped()
                outcome = "partial_failure"
                current["phase"] = "finished"
                if current["plan"]["effects"]["may_start"]:
                    components["readiness"] = "failed"
        except (OSError, ValueError, ServiceError, subprocess.SubprocessError, KeyError, TypeError):
            pass
        return {
            "outcome": outcome,
            "components": components,
            "error": {"code": "outcome_uncertain" if outcome == "uncertain" else "operation_failed"},
            "recovery_actions": ["inspect", "preflight"],
        }

    def _prepare_configuration(self, plan: dict[str, Any], *, secrets: dict[str, str] | None = None) -> dict[str, Any]:
        snapshot = self.controller.operation_snapshot()
        options = plan["options"]
        values = self._candidate_values(snapshot, options, secrets=secrets, placeholder_secrets=False)
        content = "".join(f"{key}={shlex.quote(value)}\n" for key, value in sorted(values.items())).encode("utf-8")
        directory = self.store.directory / "configurations"
        protect_directory(directory, create=True)
        path = directory / f"{protocol.digest(values)}.env"
        if path.exists():
            if read_protected_file(path).content != content:
                raise OpsError("configuration_conflict")
        else:
            write_protected_file(path, content)
        return {"path": str(path), "identity": asdict(read_protected_file(path).identity)}

    def _save_generation_settings(self, snapshot: dict[str, Any], candidate: Path) -> bool:
        """Submit only the two public fields to the current local Server before a restart."""
        import httpx2

        from powercontext.builtin.persistence.migrations.connections import MaintenanceConnections
        from powercontext.server.configuration import server_settings_context
        from powercontext.server.managed_configuration import _read_existing

        current = self._configuration(snapshot).values
        definition = snapshot["registration"]["definition"]
        root = Path(definition["data_dir"]) if definition.get("data_dir") else None
        summary = _configuration_summary(current, data_dir=root)
        if not summary.database_path.is_file():
            return False
        settings = _local_settings(current, data_dir=summary.data_dir)
        initialized, stored, _ = MaintenanceConnections(settings.database).run(
            lambda connection, _identity, _guard: _read_existing(connection, settings.config_id)
        )
        if "global" not in initialized:
            return False
        token = settings.auth.token
        values = load_protected_environment_file(candidate).values
        # Only read the explicit proposal. Managed resolution would substitute the old model.
        proposal = {
            k: v
            for k, v in values.items()
            if k.upper()
            in {"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL", "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL"}
        }
        with server_settings_context(environment=proposal, data_dir=summary.data_dir) as proposed:
            models = proposed.inference.model_dump(mode="json", include={"generation_model", "generation_base_url"})
            items = [{"name": name, "value": value} for name, value in models.items() if stored.get(name) != value]
        if not items:
            return False
        if snapshot["manager"] != "active" or snapshot["loaded"]["state"] != "owned":
            raise OpsError("configuration_conflict")
        headers = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}
        try:
            with httpx2.Client(trust_env=False, follow_redirects=False, timeout=10) as client:
                result = client.put(summary.endpoint + "/v1/config", headers=headers, json={"items": items})
                if result.status_code != 200:
                    raise OpsError("configuration_conflict")
        except httpx2.HTTPError:
            raise OpsError("outcome_uncertain") from None
        return True

    def _prune_superseded_configurations(self) -> None:
        """Delete superseded revision .env files once a terminal config_apply completes or rolls back."""
        directory = self.store.directory / "configurations"
        if not directory.exists():
            return
        try:
            snapshot = self.controller.operation_snapshot()
        except (OSError, ValueError, ServiceError, subprocess.SubprocessError, KeyError, TypeError):
            return
        registration = snapshot.get("registration")
        definition = cast(dict[str, Any], registration).get("definition") if isinstance(registration, dict) else None
        env_file = cast(dict[str, Any], definition).get("env_file") if isinstance(definition, dict) else None
        raw_path = cast(dict[str, Any], env_file).get("path") if isinstance(env_file, dict) else None
        keep: set[Path] = set()
        if isinstance(raw_path, str):
            raw = Path(raw_path)
            keep.add(raw)
            keep.add(raw.resolve())
        for candidate in directory.glob("*.env"):
            if candidate in keep or candidate.resolve() in keep:
                continue
            with suppress(OSError):
                candidate.unlink(missing_ok=True)

    def _clear_applied_staging(self, options: dict[str, Any], revision: dict[str, Any] | None) -> None:
        if not isinstance(revision, dict) or not isinstance(revision.get("path"), str):
            return
        try:
            loaded = load_protected_environment_file(Path(revision["path"]))
            summary = _configuration_summary(loaded.values, data_dir=None)
        except (OSError, ValueError):
            return
        staging = summary.data_dir / STAGING_FILENAME
        if "generation_model" in options or options.get("generation_clear"):
            clear_staged_capability(staging, capability="generation")
        if "embedding_model" in options or options.get("embedding_clear"):
            clear_staged_capability(staging, capability="embedding")

    def _mutate(
        self, plan: dict[str, Any], cancelled: Callable[[], bool], revision: dict[str, Any] | None, *, recovering: bool
    ) -> None:
        operation = plan["operation"]
        options = plan["options"]
        if operation == "register":
            path = self._configuration_path(self.controller.operation_snapshot())
            self.controller.install(
                env_file=path, start_on_login=plan["target_summary"]["start_on_login"], require_ready=True
            )
        elif operation == "config_apply":
            snapshot: dict[str, Any] = self.controller.operation_snapshot()
            if revision is None:
                raise OpsError("record_invalid")
            path = Path(revision["path"])
            definition = snapshot["registration"]["definition"]
            changed_core = False
            if not recovering and ("generation_model" in options or options.get("generation_clear")):
                changed_core = self._save_generation_settings(snapshot, path)
            self.controller.configure(
                env_file=path,
                start_on_login=options.get("start_on_login", definition.get("start_on_login", True)),
                restart=plan["effects"]["may_start"] and not recovering,
                cancelled=cancelled,
                # Restoring the old file after a Core update could send the previous
                # credential to a new endpoint. Leave the failed start for inspection.
                rollback_on_start_failure=self._has_model_options(options) and not recovering and not changed_core,
            )
        else:
            methods = {
                "start": self.controller.start,
                "stop": self.controller.stop,
                "restart": self.controller.restart,
                "remove_registration": self.controller.uninstall,
            }
            methods[operation]()
