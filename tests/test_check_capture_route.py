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

"""The standalone deployment check must be reproducible, offline and safe to share."""

import json
import sys
from dataclasses import asdict

import pytest
from check_capture_route import check_route, main

GATEWAY = "https://gateway.example/gateway/v1"
GENERATION = "POWERCONTEXT_SERVER_INFERENCE_GENERATION_"


def core_config(url=GATEWAY, marker=None):
    headers = {"Authorization": "Bearer secret-value"}
    if marker is not None:
        headers["x-Powercontext-TURN"] = marker
    inference = {"generation_model": "openai:secret-model", "generation_base_url": url, "generation_headers": headers}
    return f"POWERCONTEXT_SERVER_INFERENCE='{json.dumps(inference)}'\n"


@pytest.mark.parametrize(
    ("url", "marker", "capture", "route", "expected", "code"),
    [
        (GATEWAY + "/", None, "on", "auto", "potential_feedback_loop", 1),
        (GATEWAY, "Internal", "on", "auto", "path_excluded", 0),
        (GATEWAY, "internal", "unknown", "auto", "path_excluded", 0),
        (GATEWAY, "true", "on", "auto", "invalid_configuration", 2),
        (GATEWAY, "internal,internal", "off", "auto", "invalid_configuration", 2),
        (GATEWAY, "\u0131nternal", "on", "auto", "invalid_configuration", 2),
        (GATEWAY, None, "off", "auto", "path_excluded", 0),
        (GATEWAY, None, "unknown", "auto", "insufficient_information", 3),
        (GATEWAY, None, "on", "direct", "invalid_configuration", 2),
        ("https://provider.example", None, "on", "direct", "path_excluded", 0),
        ("https://proxy.example", None, "on", "auto", "insufficient_information", 3),
        ("https://proxy.example", None, "on", "gateway", "potential_feedback_loop", 1),
        (None, None, "on", "auto", "insufficient_information", 3),
    ],
)
def test_text_json_and_debug(tmp_path, monkeypatch, capsys, url, marker, capture, route, expected, code):
    config = tmp_path / "secret-config.env"
    original = core_config(url, marker).encode()
    config.write_bytes(original)
    args = ["check", "--core-env", str(config), "--gateway-url", GATEWAY, "--capture", capture, "--route", route]
    monkeypatch.setattr(sys, "argv", args)
    assert main() == code
    text = capsys.readouterr()
    monkeypatch.setattr(sys, "argv", [*args, "--json", "--debug"])
    assert main() == code
    machine = capsys.readouterr()
    finding = json.loads(machine.out)
    assert finding["finding"] == expected
    assert text.out.splitlines() == [finding["finding"], finding["reason"], finding["next_step"]]
    assert "Offline" in machine.err
    for sensitive in ("secret", "Authorization", "gateway.example", "generation_headers"):
        assert sensitive not in text.out + text.err + machine.out + machine.err
    if code == 1:
        assert "Scope" in finding["next_step"]
    if marker == "true":
        assert "400" in finding["reason"]
    assert config.read_bytes() == original


def test_file_native_flat_overrides_and_server_run_precedence(tmp_path, monkeypatch):
    nested = tmp_path / "nested.env"
    nested.write_text(core_config())
    flat = tmp_path / "flat.env"
    flat.write_text(f"{GENERATION}MODEL=openai:demo\n{GENERATION}BASE_URL={GATEWAY}\n")
    conflicting = tmp_path / "conflict.env"
    conflicting.write_text(core_config("https://other.example") + f"{GENERATION}BASE_URL={GATEWAY}\n")
    monkeypatch.setenv(f"{GENERATION}BASE_URL", "https://process.example")

    expected = check_route(nested, GATEWAY, "on", "auto")
    assert expected.finding == "potential_feedback_loop"
    assert check_route(flat, GATEWAY, "on", "auto") == expected
    assert check_route(conflicting, GATEWAY, "on", "auto") == expected
    assert check_route(conflicting, GATEWAY, "on", "auto", process_overrides=True).finding == "insufficient_information"


@pytest.mark.parametrize(
    "bad", ["secret-value", "POWERCONTEXT_SERVER_INFERENCE=secret-value", "POWERCONTEXT_SERVER_HTTP_PORT=secret-value"]
)
def test_invalid_and_missing_information_are_distinct(tmp_path, bad):
    config = tmp_path / "secret-location"
    config.write_text(bad)
    invalid = check_route(config, GATEWAY, "on", "auto")
    assert invalid.finding == "invalid_configuration"
    assert "secret" not in json.dumps(asdict(invalid))
    config.write_text("")
    assert check_route(config, GATEWAY, "on", "auto").finding == "insufficient_information"
    assert check_route(config, "private-url", "on", "auto").finding == "invalid_configuration"
    assert check_route(config, None, "on", "auto").finding == "insufficient_information"


def test_invalid_inputs_do_not_reveal_server_validation_or_argument_values(tmp_path, monkeypatch, capsys):
    config = tmp_path / "secret-file"
    config.write_text(
        core_config() + GENERATION + """HEADERS='{"X-PowerContext-Turn":"internal","x-powercontext-turn":"secret"}'\n"""
    )
    args = ["check", "--core-env", str(config), "--gateway-url", GATEWAY, "--capture", "on", "--debug", "--json"]
    monkeypatch.setattr(sys, "argv", args)
    assert main() == 2
    result = capsys.readouterr()
    assert json.loads(result.out)["finding"] == "invalid_configuration"
    assert "secret" not in result.out + result.err
    monkeypatch.setattr(sys, "argv", [*args, "--unknown=secret"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "secret" not in capsys.readouterr().err
