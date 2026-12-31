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

"""Exercise the offline Gateway check against real Server settings and synthetic inputs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from check_gateway_capture import main

_GATEWAY = "https://gateway.example/gateway/v1"
_PROXY = "https://proxy.example/v1"
_MODEL = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:demo\n"
_CANARY = "sample-secret-never-print"


def _config(endpoint: str = _GATEWAY, marker: str | None = None) -> str:
    headers = {"Authorization": f"Bearer {_CANARY}"}
    if marker is not None:
        headers["x-POWERCONTEXT-turn"] = marker
    return (
        f"{_MODEL}"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={endpoint}\n"
        f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS='{json.dumps(headers)}'\n"
    )


def _run(path: Path, capsys: pytest.CaptureFixture[str], *args: str, expected: int) -> dict[str, str]:
    before = path.read_bytes()
    command = ["--env-file", str(path), *args]
    assert main(command) == expected
    terminal = capsys.readouterr()
    assert path.read_bytes() == before
    assert main([*command, "--json", "--debug"]) == expected
    machine = capsys.readouterr()
    assert path.read_bytes() == before
    for stream in (terminal.out, terminal.err, machine.out, machine.err):
        for private in (_CANARY, "Authorization", "Bearer", "POWERCONTEXT_SERVER_", "example/", str(path)):
            assert private not in stream
    report = json.loads(machine.out)
    assert report == dict(line.split(": ", 1) for line in terminal.out.splitlines())
    assert report["reason"] and report["next_step"]
    return report


@pytest.mark.parametrize(
    ("marker", "capture", "endpoint", "route", "expected", "finding"),
    [
        (None, "on", _GATEWAY + "/", "auto", 1, "potential_feedback_loop"),
        ("Internal", "on", _GATEWAY, "auto", 0, "ruled_out"),
        ("internal", "on", _GATEWAY, "auto", 0, "ruled_out"),
        ("true", "on", _GATEWAY, "auto", 2, "input_error"),
        ("true", "off", _GATEWAY, "auto", 2, "input_error"),
        ("internal,internal", "on", _GATEWAY, "auto", 2, "input_error"),
        ("İNTERNAL", "on", _GATEWAY, "auto", 2, "input_error"),
        (None, "off", _GATEWAY, "auto", 0, "ruled_out"),
        (None, "on", _PROXY, "direct", 0, "ruled_out"),
        (None, "on", _PROXY, "auto", 3, "insufficient_information"),
        (None, "on", f"https://example:{_CANARY}@proxy.example/v1", "auto", 3, "insufficient_information"),
        (None, "on", _PROXY, "gateway", 1, "potential_feedback_loop"),
        (None, "on", _GATEWAY, "direct", 2, "input_error"),
    ],
)
def test_capture_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    marker: str | None,
    capture: str,
    endpoint: str,
    route: str,
    expected: int,
    finding: str,
) -> None:
    path = tmp_path / "core.env"
    path.write_text(_config(endpoint, marker))
    report = _run(path, capsys, "--gateway-url", _GATEWAY, "--route", route, "--capture", capture, expected=expected)
    assert report["finding"] == finding
    if expected == 1:
        assert "Scope" in report["next_step"]
    if marker == "true":
        assert "400" in report["reason"]


def test_loader_precedence(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "core.env"
    args = ["--gateway-url", _GATEWAY, "--capture", "on"]
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL", _PROXY)
    path.write_text(_config(marker="Internal"))
    flat = _run(path, capsys, *args, expected=0)
    inference = {
        "generation_model": "openai:demo",
        "generation_base_url": _GATEWAY,
        "generation_headers": {"X-PowerContext-Turn": "Internal"},
    }
    nested = f"POWERCONTEXT_SERVER_INFERENCE='{json.dumps(inference)}'\n"
    path.write_text(nested)
    assert _run(path, capsys, *args, expected=0) == flat
    path.write_text(nested + 'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'\n')
    report = _run(path, capsys, *args, expected=2)
    assert "400" in report["reason"]


@pytest.mark.parametrize(
    ("config", "args"),
    [
        (_MODEL, ["--gateway-url", _GATEWAY, "--capture", "on"]),
        (_config(), ["--capture", "on"]),
        (_config(), ["--gateway-url", _GATEWAY]),
    ],
)
def test_missing_inputs(tmp_path: Path, capsys: pytest.CaptureFixture[str], config: str, args: list[str]) -> None:
    path = tmp_path / "core.env"
    path.write_text(config)
    assert _run(path, capsys, *args, expected=3)["finding"] == "insufficient_information"


@pytest.mark.parametrize(
    ("config", "args"),
    [
        (_config(marker=_CANARY), ["--gateway-url", _GATEWAY, "--capture", "on"]),
        (_config(endpoint=_CANARY), []),
        (_config(marker=""), ["--gateway-url", _GATEWAY]),
        (
            _config(marker="internal").replace('"Authorization"', '"X-PowerContext-Turn"'),
            ["--gateway-url", _GATEWAY, "--capture", "on"],
        ),
        (_config(marker="internal") + f"BAD-{_CANARY}=1\n", []),
        (f"POWERCONTEXT_SERVER_INFERENCE='{_CANARY}'\n", []),
        (_config(), ["--gateway-url", _CANARY]),
        (_config(), ["--capture", _CANARY]),
    ],
)
def test_invalid_inputs_stay_private(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], config: str, args: list[str]
) -> None:
    path = tmp_path / f"{_CANARY}.env"
    path.write_text(config)
    assert _run(path, capsys, *args, expected=2)["finding"] == "input_error"
