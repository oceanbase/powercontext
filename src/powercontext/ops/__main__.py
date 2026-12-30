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

"""One bounded JSON request per independent Ops process."""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path
from typing import Any

from powercontext.ops import protocol
from powercontext.ops.protocol import OpsError


def _emit(message: dict[str, Any]) -> None:
    payload = protocol.canonical(message)
    if len(payload) > protocol.MAX_MESSAGE_BYTES:
        raise OpsError("response_too_large")
    sys.stdout.buffer.write(payload + b"\n")
    sys.stdout.buffer.flush()


def _server_request(args: argparse.Namespace, request: dict[str, Any]) -> dict[str, Any]:
    from powercontext.ops.runtime import Ops, TargetBinding

    if args.catalog_file is not None:
        if args.catalog_sha256 is None or args.state_dir is not None:
            raise OpsError("invalid_managed_binding")
        from powercontext.ops.installer import ManagedInstaller, ManagedLayout
        from powercontext.ops.resources import ResourceCatalog

        catalog = ResourceCatalog.read(args.catalog_file, args.catalog_sha256)
        installer = ManagedInstaller(catalog, catalog.select_current(), ManagedLayout.current_user())
        ops = Ops(installer.target(), installer.layout.state, installer=installer)
    else:
        if args.state_dir is None or args.catalog_sha256 is not None:
            raise OpsError("invalid_target_binding")
        ops = Ops(TargetBinding.read(args.target_file), args.state_dir)
    return ops.handle(request, emit=_emit)


class _VerifierInterrupted(SystemExit):
    """The bridge cancelled this verifier."""


def _interrupt_verifier(signum: int, _frame: object) -> None:
    # Unwind the group guard immediately. On KeyboardInterrupt, Popen.wait()
    # first waits for a child that never received SIGINT in its separate session.
    raise _VerifierInterrupted(128 + signum)


def main() -> int:
    parser = argparse.ArgumentParser(description="Explicitly authorized local PowerContext service operations")
    binding = parser.add_mutually_exclusive_group(required=True)
    binding.add_argument("--host-only", action="store_true", help="Inspect local Agent Hosts without a Server binding")
    binding.add_argument("--target-file", type=Path, help="Private operator-owned target binding")
    binding.add_argument("--catalog-file", type=Path, help="Private producer catalog for fixed managed installation")
    parser.add_argument("--catalog-sha256", help="Catalog digest pinned by the trusted distribution")
    parser.add_argument(
        "--state-dir", type=Path, help="Stable private operation directory for an operator-owned target"
    )
    args = parser.parse_args()
    request_id = None
    version = protocol.PROTOCOL_VERSION
    try:
        data = sys.stdin.buffer.readline(protocol.MAX_MESSAGE_BYTES + 1)
        if len(data) > protocol.MAX_MESSAGE_BYTES:
            raise OpsError("request_too_large")  # noqa: TRY301
        value = protocol.decode(data)
        if (
            isinstance(value, dict)
            and type(value.get("protocol_version")) is int
            and value.get("protocol_version") == protocol.AGENT_PROTOCOL_VERSION
        ):
            version = protocol.AGENT_PROTOCOL_VERSION
            request_id = protocol.identifier(value.get("request_id"))
        request = protocol.request(value)
        request_id = request["request_id"]
        if version == protocol.AGENT_PROTOCOL_VERSION:
            if os.name == "posix" and request["action"] == "agent_verify":
                # A launcher may ignore or block SIGINT. Install the handler before
                # unblocking pending cancellation and before any native probe.
                signal.signal(signal.SIGINT, _interrupt_verifier)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
            from powercontext.ops import agents

            result = agents.handle(request)
        elif args.host_only:
            raise OpsError("invalid_target_binding")  # noqa: TRY301
        else:
            result = _server_request(args, request)
    except OpsError as error:
        result = {
            "protocol_version": version,
            "request_id": request_id,
            "type": "result",
            "outcome": "rejected",
            "error": {"code": error.code},
        }
    except (OSError, ValueError):
        result = {
            "protocol_version": version,
            "request_id": request_id,
            "type": "result",
            "outcome": "rejected",
            "error": {"code": "invalid_input_or_binding"},
        }
    _emit(result)
    return 0 if result.get("outcome") in {"succeeded", "pending"} else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except _VerifierInterrupted:
        # Desktop kills this worker one second after the interrupt, and stopping the
        # native group can take half of that. Interpreter teardown uses up the rest on
        # a slow machine. Cleanup is complete here, so leave without it.
        os._exit(128 + signal.SIGINT)
