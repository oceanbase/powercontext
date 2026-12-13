# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from dotenv import dotenv_values
from markdown_it import MarkdownIt
from pydantic import SecretStr
from typer.testing import CliRunner

from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.cli.config import app
from powercontext.server.configuration import server_settings_context


@pytest.mark.parametrize("locale", ["en", "zh"])
@pytest.mark.parametrize("backend", ["sqlite", "oceanbase"])
def test_agent_install_storage_choice_survives_configuration(tmp_path: Path, locale: str, backend: str) -> None:
    page = Path(__file__).resolve().parents[1] / "docs" / locale / "docs/get-started/agent-install.md"
    blocks = [
        token.content
        for token in MarkdownIt().parse(page.read_text(encoding="utf-8"))
        if token.type == "fence"
        and token.info == "dotenv"
        and dotenv_values(stream=StringIO(token.content)).get("POWERCONTEXT_SERVER_DATABASE_KIND") == backend
    ]
    assert blocks, f"{locale} Agent installation guide has no {backend} configuration choice"

    password = "documentation-test-password"  # noqa: S105
    expected_url = (
        f"sqlite+aiosqlite:///{tmp_path.as_posix()}/powercontext/powercontext.db"
        if backend == "sqlite"
        else f"mysql+aoceanbase://user%40tenant:{password}@database.example:2881/powercontext?charset=utf8mb4"
    )
    runner = CliRunner()
    environment = tmp_path / "server.env"
    for block in blocks:
        configured = block.replace("<HOME>", tmp_path.as_posix())
        if backend == "oceanbase":
            configured = configured.replace(
                "POWERCONTEXT_SERVER_DATABASE_URL=\n", f"POWERCONTEXT_SERVER_DATABASE_URL={expected_url}\n"
            )
        environment.write_text(configured, encoding="utf-8")

        validated = runner.invoke(app, ["validate", "--env-file", str(environment)])
        assert validated.exit_code == 0, validated.output
        with server_settings_context(env_file=environment) as settings:
            assert isinstance(settings.database, (SQLiteConfig, OceanBaseConfig))
            assert settings.database.kind == backend
            url = settings.database.url
            assert (url.get_secret_value() if isinstance(url, SecretStr) else url) == expected_url

        shown = runner.invoke(app, ["show", "--env-file", str(environment)])
        assert shown.exit_code == 0, shown.output
        assert f"POWERCONTEXT_SERVER_DATABASE_KIND={backend}" in shown.output
        assert "POWERCONTEXT_SERVER_DATABASE_URL=<redacted>" in shown.output
        assert password not in shown.output
