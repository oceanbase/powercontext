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

from __future__ import annotations

import json
import time
from io import StringIO
from pathlib import Path
from types import ModuleType

import pytest

from tests.lifecycle_support import RESOLVE, Reply
from tests.lifecycle_support import lifecycle_server as lifecycle_server

STATS = "/v1/stats"


@pytest.fixture
def server(lifecycle_server, monkeypatch, tmp_path):
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps({"workspace": {"current_dir": str(tmp_path)}})))
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_SERVER_URL", lifecycle_server.url)
    lifecycle_server.routes[STATS] = Reply(200, _stats(0))
    return lifecycle_server


def _stats(reduction: int) -> dict[str, object]:
    return {
        "recall": {
            "totals": {
                "preparations": 5,
                "ready_preparations": 4,
                "comparable_preparations": 3,
                "baseline_tokens": 3_000,
                "recalled_tokens": 1_800,
                "token_reduction": reduction,
            }
        }
    }


def test_formats_two_windows_with_honest_signed_wording(statusline_module: ModuleType) -> None:
    assert statusline_module.format_statusline(_stats(1_200), _stats(-250), color=False) == (
        "● PC online · saved 1.2k today · cost 250 in 30d"
    )
    assert statusline_module.format_statusline({}, {}, color=False) == ("● PC online · no data today · no data in 30d")
    assert statusline_module.compact_tokens(12_500) == "13k"
    assert statusline_module.compact_tokens(1_250) == "1.3k"


def _without_estimate() -> dict[str, object]:
    """A valid window where estimation is disabled: no comparable preparations."""

    return {
        "recall": {
            "estimator": None,
            "totals": {
                "preparations": 0,
                "ready_preparations": 0,
                "comparable_preparations": 0,
                "baseline_tokens": 0,
                "recalled_tokens": 0,
                "token_reduction": 0,
            },
        }
    }


def test_a_window_without_estimates_reads_as_unavailable_not_zero(statusline_module: ModuleType) -> None:
    assert statusline_module.format_statusline(_without_estimate(), _without_estimate(), color=False) == (
        "● PC online · no data today · no data in 30d"
    )
    # A window that measured comparable preparations still reports a genuine zero.
    assert statusline_module.format_statusline(_stats(0), _stats(0), color=False) == (
        "● PC online · saved 0 today · saved 0 in 30d"
    )


def test_render_uses_claude_workspace_and_both_periods(server, statusline_module):
    server.routes[STATS] = lambda request: Reply(200, _stats(1200 if request.body["period"] == "today" else -250))
    rendered = statusline_module.render("http://127.0.0.1:9000")
    assert "PC online" in rendered
    assert "saved 1.2k today" in rendered
    assert "cost 250 in 30d" in rendered
    (lookup,) = server.bodies(RESOLVE)
    assert lookup["binding_keys"][-1]["kind"] == "workspace"
    stats = server.bodies(STATS)
    assert sorted(r["period"] for r in stats) == ["30d", "today"]
    for request in stats:
        assert request["selection"] == {"mode": "exact", "scope_ids": ["scope:test"]}


@pytest.mark.parametrize(
    ("path", "reply", "expected"),
    [
        (RESOLVE, Reply(401, {}), "PC auth failed"),
        (RESOLVE, Reply(404, {"detail": "Not Found"}), "PC version mismatch"),
        (RESOLVE, Reply(404, {"error": {"code": "scope_not_found"}}), "PC invalid response"),
        (RESOLVE, Reply(503, {}), "PC offline · run powercontext doctor"),
        (RESOLVE, Reply(500, {}), "PC invalid response"),
        (RESOLVE, Reply(200, b"not-json"), "PC invalid response"),
        (STATS, Reply(401, {}), "PC auth failed"),
        (STATS, Reply(503, {}), "PC offline · run powercontext doctor"),
        (STATS, Reply(500, {}), "PC invalid response"),
        (STATS, Reply(200, {"recall": {"totals": {}}}), "PC invalid response"),
        (STATS, Reply(200, b'{"recall":', truncated="chunked"), "PC offline · run powercontext doctor"),
        (STATS, Reply(200, b'{"recall":', truncated="content-length"), "PC offline · run powercontext doctor"),
    ],
)
def test_render_reports_lookup_and_stats_failures(server, statusline_module, path, reply, expected):
    server.routes[path] = reply
    rendered = statusline_module.render("http://127.0.0.1:9000")
    assert expected in rendered
    if path == RESOLVE:
        assert not server.bodies(STATS)


@pytest.mark.parametrize(
    ("payload", "expected"), [(_stats(0), "saved 0 today"), (_without_estimate(), "no data today")]
)
def test_valid_windows_stay_online(server, statusline_module, payload, expected):
    server.routes[STATS] = Reply(200, payload)
    rendered = statusline_module.render("http://127.0.0.1:9000")
    assert "PC online" in rendered
    assert expected in rendered


@pytest.mark.parametrize(
    ("path", "framing", "timeout", "budget"),
    [
        (RESOLVE, None, "5", "0.2"),
        (RESOLVE, None, "0.3", "2"),
        (STATS, None, "5", "0.2"),
        (STATS, "chunked", "5", "0.2"),
    ],
)
def test_slow_response_stops_before_next_window(server, statusline_module, monkeypatch, path, framing, timeout, budget):
    server.routes[path] = Reply(200, b"x" * 200, drip=True, truncated=framing)
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_REQUEST_TIMEOUT_SECONDS", timeout)
    monkeypatch.setenv("POWERCONTEXT_CLAUDE_HTTP_BUDGET_SECONDS", budget)
    started = time.monotonic()
    rendered = statusline_module.render("http://127.0.0.1:9000")
    assert time.monotonic() - started < 1
    assert "PC offline" in rendered
    assert [r["period"] for r in server.bodies(STATS)] == (["today"] if path == STATS else [])


def test_render_fails_open_without_writing_diagnostics(statusline_module: ModuleType, monkeypatch) -> None:
    monkeypatch.setattr(statusline_module.sys, "stdin", StringIO("not-json"))

    assert "PC invalid response" in statusline_module.render("http://127.0.0.1:8000")


def _write_credentials(root: Path, *, server_url: str, authorization: str) -> None:
    credential = root / "powercontext" / "credentials.json"
    credential.parent.mkdir()
    credential.write_text(
        json.dumps({"version": 1, "server_url": server_url, "authorization": authorization}),
        encoding="utf-8",
    )
    credential.chmod(0o600)


@pytest.mark.parametrize("matching", [True, False])
def test_render_sends_saved_authorization_only_to_its_endpoint(
    server, statusline_module, monkeypatch, tmp_path, matching
):
    for name in (
        "POWERCONTEXT_CLAUDE_SERVER_URL",
        "POWERCONTEXT_CLAUDE_AUTHORIZATION",
        "CLAUDE_PLUGIN_OPTION_SERVER_URL",
        "POWERCONTEXT_CLIENT_SERVER_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    _write_credentials(
        tmp_path, server_url=server.url if matching else "http://127.0.0.1:8000", authorization="Bearer host-token"
    )
    assert "PC online" in statusline_module.render(server.url)
    assert {r.headers.get("Authorization") for r in server.requests} == {"Bearer host-token" if matching else None}


def test_the_reduction_helpers_return_an_int_or_none_not_the_totals(statusline_module: ModuleType) -> None:
    """A well-formed window yields numbers, never the validated totals mapping.

    The display helper resolves a missing estimate to ``None`` (unavailable), while
    the validity helper still reads the well-formed zero so the integration stays
    online.
    """

    assert statusline_module.token_reduction(_without_estimate()) == 0
    assert statusline_module.measured_reduction(_without_estimate()) is None
    assert statusline_module.token_reduction(_stats(0)) == 0
    assert statusline_module.measured_reduction(_stats(0)) == 0
