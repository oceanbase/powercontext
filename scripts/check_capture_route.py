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

"""Check one standalone Core background generation route without starting any service."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NoReturn

from pydantic import AnyHttpUrl
from typing_extensions import override

from powercontext.builtin.runtime.config import InferenceConfig
from powercontext.server.configuration import ServerConfigurationError, server_settings_context


@dataclass(frozen=True)
class Finding:
    finding: str
    reason: str
    next_step: str


INVALID = Finding(
    "invalid_configuration",
    "The supplied Core configuration or Gateway URL is invalid.",
    "Check the environment file, generation settings and the Gateway HTTP(S) base URL.",
)
MISSING = Finding(
    "insufficient_information",
    "The background generation route or Gateway endpoint is missing.",
    "Verify the effective generation model and both model base URLs.",
)
DIRECT = Finding(
    "path_excluded",
    "The operator verified that background generation bypasses this Gateway.",
    "Recheck this route if proxy or provider settings change.",
)
UNRESOLVED = Finding(
    "insufficient_information",
    "Different URLs alone cannot establish how a proxy routes background generation.",
    "Verify the proxy destination and header forwarding before specifying a verified route.",
)


def _endpoint(url: AnyHttpUrl) -> tuple[str, str | None, int | None, str]:
    # Compare the HTTP origin and model path. Credentials and query parameters never enter a report.
    return url.scheme, url.host, url.port, (url.path or "").rstrip("/")


def _gateway_finding(inference: InferenceConfig, capture: str) -> Finding:
    marker = next(
        (
            value.get_secret_value()
            for key, value in inference.generation_headers.items()
            if key.lower() == "x-powercontext-turn"
        ),
        None,
    )
    if marker is not None:
        if not marker.isascii() or marker.lower() != "internal":
            return Finding(
                "invalid_configuration",
                "The Gateway rejects the background turn header with HTTP 400.",
                "Check that background generation sends a single X-PowerContext-Turn value of internal.",
            )
        return Finding(
            "path_excluded",
            "The Gateway skips turn capture for the background internal marker.",
            "Verify that intermediaries preserve this marker only on background requests.",
        )
    if capture == "off":
        return Finding(
            "path_excluded",
            "Turn capture is disabled on this Gateway.",
            "Recheck the background route before enabling capture.",
        )
    if capture == "unknown":
        return Finding(
            "insufficient_information",
            "Gateway capture status is unknown.",
            "Verify the effective PC_GATEWAY_SEDIMENT setting on this Gateway.",
        )
    return Finding(
        "potential_feedback_loop",
        "Background generation reaches a capturing Gateway without an internal turn marker. This cannot establish that a loop occurred.",
        "Verify the target Scope. Check X-PowerContext-Turn: internal only for background generation, never ordinary user traffic.",
    )


def check_route(
    env_file: Path, gateway_url: str | None, capture: str, route: str, *, process_overrides: bool = False
) -> Finding:
    """Apply the same environment-file loader as Core and return only fixed diagnostics."""
    try:
        gateway = AnyHttpUrl(gateway_url) if gateway_url is not None else None
        with server_settings_context(env_file=env_file, process_environment_overrides=process_overrides) as settings:
            inference = settings.inference
    except (ServerConfigurationError, ValueError, OSError):
        return INVALID
    if capture not in {"on", "off", "unknown"} or route not in {"auto", "direct", "gateway"}:
        return Finding("invalid_configuration", "Invalid routing or capture option.", "Check --route and --capture.")
    generation = inference.generation_base_url
    if not inference.generation_model or generation is None or gateway is None:
        return MISSING
    same = _endpoint(generation) == _endpoint(gateway)
    if route == "direct":
        if same:
            return Finding(
                "invalid_configuration",
                "A direct route conflicts with matching Gateway and generation endpoints.",
                "Verify the background route and remove the conflicting assertion.",
            )
        return DIRECT
    if not same and route != "gateway":
        return UNRESOLVED
    return _gateway_finding(inference, capture)


class _Parser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> NoReturn:
        # argparse otherwise repeats unrecognized option values, possibly including a private URL.
        self.exit(2, "Invalid arguments. See --help for the required inputs.\n")


def main() -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--core-env", required=True, type=Path, help="Explicit Core environment file")
    parser.add_argument("--gateway-url", help="Gateway model base URL without credentials")
    parser.add_argument("--capture", default="unknown", help="Effective PC_GATEWAY_SEDIMENT: on, off or unknown")
    parser.add_argument("--route", default="auto", help="auto, or an independently verified direct or gateway route")
    parser.add_argument(
        "--process-overrides", action="store_true", help="Use server run process environment precedence"
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--debug", action="store_true", help="Explain which settings source was used, without values")
    args = parser.parse_args()
    if args.debug:
        source = "server run precedence" if args.process_overrides else "explicit file precedence"
        print(f"Offline background generation check ({source}). No live routing probes.", file=sys.stderr)
    result = check_route(
        args.core_env, args.gateway_url, args.capture, args.route, process_overrides=args.process_overrides
    )
    if args.json:
        print(json.dumps(asdict(result)))
    else:
        print(f"{result.finding}\n{result.reason}\n{result.next_step}")
    return {
        "path_excluded": 0,
        "potential_feedback_loop": 1,
        "invalid_configuration": 2,
        "insufficient_information": 3,
    }[result.finding]


if __name__ == "__main__":
    raise SystemExit(main())
