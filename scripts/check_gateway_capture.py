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

"""Check standalone Core background generation for a Gateway capture feedback path, offline."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Never
from urllib.parse import SplitResult, urlsplit

from httpx2 import URL, InvalidURL
from httpx2._utils import URLPattern, get_environment_proxies
from pydantic import AnyHttpUrl
from typing_extensions import override

from powercontext.builtin.runtime.config import InferenceConfig
from powercontext.server.configuration import server_settings_context

_EXIT_CODES = {"ruled_out": 0, "potential_feedback_loop": 1, "input_error": 2, "insufficient_information": 3}


@dataclass(frozen=True)
class Report:
    finding: str
    reason: str
    next_step: str


class _Parser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> Never:
        # argparse 的默认消息可能回显含凭据的参数。
        raise ValueError


def _arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--env-file", required=True, type=Path, help="Explicit Core environment file")
    parser.add_argument("--gateway-url", help="Gateway model base URL, without credentials")
    parser.add_argument("--capture", choices=("on", "off"), help="Effective PC_GATEWAY_SEDIMENT (omit if unknown)")
    parser.add_argument(
        "--route",
        choices=("auto", "direct", "gateway"),
        default="auto",
        help="Compare endpoints (auto) or supply a verified route for proxies or different URLs",
    )
    parser.add_argument("--json", action="store_true", help="Print one JSON report")
    parser.add_argument("--debug", action="store_true", help="Print only route and marker classifications on stderr")
    return parser.parse_args(argv)


def _assess(route: str, capture: str | None, marker: str) -> Report:
    if route == "direct":
        return Report(
            "ruled_out",
            "The verified background route bypasses this Gateway.",
            "Recheck if the background route changes.",
        )
    # Gateway 先校验标记。即使关闭采集也会拒绝无效标记。
    if route == "gateway" and marker == "invalid":
        return Report(
            "input_error",
            "The Gateway rejects this background turn marker with HTTP 400.",
            "Check that background generation sends a single X-PowerContext-Turn value of internal.",
        )
    if capture == "off":
        return Report(
            "ruled_out",
            "Capture is disabled on this Gateway.",
            "Recheck the background route before enabling capture.",
        )
    if marker == "internal":
        return Report(
            "ruled_out",
            "The internal marker excludes this background request from Gateway capture.",
            "Verify that any proxy preserves the background marker.",
        )
    if route == "unknown":
        return Report(
            "insufficient_information",
            "The endpoint or proxy settings do not establish the background route.",
            "Trace the proxy mapping and supply --route gateway or --route direct only after verification.",
        )
    if capture is None:
        return Report(
            "insufficient_information",
            "The Gateway capture setting is unknown.",
            "Verify PC_GATEWAY_SEDIMENT for this Gateway and supply --capture on or off.",
        )
    return Report(
        "potential_feedback_loop",
        "Unmarked background requests reach a Gateway with capture enabled.",
        "Check whether capture writes to the Scope being processed. Verify the internal marker for background generation only.",
    )


def _endpoint(url: AnyHttpUrl) -> SplitResult:
    parts = urlsplit(str(url))
    return parts._replace(path=parts.path.removesuffix("/"))


def _marker(value: str | None) -> str:
    if value is None:
        return "absent"
    return "internal" if value.isascii() and value.lower() == "internal" else "invalid"


def _generation_target(inference: InferenceConfig) -> tuple[AnyHttpUrl | None, str | None]:
    adapter = (inference.generation_model or "").partition(":")[0]
    endpoint = inference.generation_base_url
    turn = "x-powercontext-turn"
    markers: dict[str, str] = {}
    env_prefix = {
        "openai": "OPENAI",
        "openai-chat": "OPENAI",
        "openai-responses": "OPENAI",
        "anthropic": "ANTHROPIC",
    }.get(adapter)
    if env_prefix:
        fallback = os.getenv(f"{env_prefix}_BASE_URL")
        if endpoint is None and fallback is not None:
            endpoint = AnyHttpUrl(fallback)
        # SDK 先按原名合并环境和显式请求头。再以大小写无关的方式构建请求。
        for line in os.getenv(f"{env_prefix}_CUSTOM_HEADERS", "").split("\n"):
            key, separator, value = line.partition(":")
            if separator and key.strip().lower() == turn:
                markers[key.strip()] = value.strip()
    for key, secret in inference.generation_headers.items():
        if key.lower() == turn:
            markers[key] = secret.get_secret_value()
    return endpoint, next(reversed(markers.values()), None)


def _uses_proxy(endpoint: AnyHttpUrl) -> bool:
    # 沿用 Core 使用的 HTTPX2 匹配顺序。尤其是含端口的 NO_PROXY 例外。
    url = URL(str(endpoint))
    mounts = {URLPattern(key): proxy for key, proxy in get_environment_proxies().items()}
    return next((mounts[pattern] is not None for pattern in sorted(mounts) if pattern.matches(url)), False)


def _check(args: argparse.Namespace) -> Report:
    try:
        gateway = AnyHttpUrl(args.gateway_url) if args.gateway_url is not None else None
    except ValueError:
        return Report("input_error", "Invalid Gateway endpoint.", "Supply an HTTP(S) model base URL.")
    try:
        with server_settings_context(env_file=args.env_file) as settings:
            endpoint, turn = _generation_target(settings.inference)
            # 启用推理保护时 Core 指定独立 transport。不加载环境代理。
            proxied = (
                endpoint is not None and settings.inference.protection.mode == "disabled" and _uses_proxy(endpoint)
            )
    except (ValueError, OSError, RuntimeError, InvalidURL):
        # 加载器的原始异常可能含完整路径、配置或密钥。
        return Report(
            "input_error",
            "Cannot load the Core configuration.",
            "Check file access, environment syntax and Server settings locally.",
        )
    if endpoint is None or gateway is None:
        return Report(
            "insufficient_information",
            "A model endpoint is missing.",
            "Verify the Core generation base URL and supply the Gateway model base URL with --gateway-url.",
        )
    matches = not proxied and _endpoint(endpoint) == _endpoint(gateway)
    if matches and args.route == "direct":
        return Report(
            "input_error",
            "The direct route conflicts with matching endpoints.",
            "Verify the background endpoint and the Gateway address.",
        )
    route = args.route
    if route == "auto":
        route = "gateway" if matches else "unknown"
    marker = _marker(turn)
    if args.debug:
        print(f"route={route} marker={marker}", file=sys.stderr)
    return _assess(route, args.capture, marker)


def main(argv: Sequence[str] | None = None) -> int:
    """Emit a redacted, read-only assessment with a distinct exit code for each finding."""
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = _arguments(argv)
    except ValueError:
        report = Report("input_error", "Invalid arguments.", "See --help for accepted options.")
    else:
        report = _check(args)
    fields = asdict(report)
    if "--json" in argv:
        print(json.dumps(fields))
    else:
        for key, value in fields.items():
            print(f"{key}: {value}")
    return _EXIT_CODES[report.finding]


if __name__ == "__main__":
    sys.exit(main())
