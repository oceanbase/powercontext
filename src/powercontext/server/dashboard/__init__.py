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

"""Mount the packaged HTML dashboard on a PowerContext Server."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.types import Scope
from typing_extensions import override

from powercontext.server.dashboard.plugin_pages import (
    plugin_artifacts,
    plugin_asset,
    plugin_client,
    plugin_forward,
    plugin_page,
)
from powercontext.server.dashboard.session import account_page, invitation_details, login, logout, save_session


class _DashboardStaticFiles(StaticFiles):
    @override
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if path.endswith((".js", ".css")):
            # Revalidate dependencies as well as entry scripts after an update.
            response.headers["Cache-Control"] = "no-cache"
        return response


def mount_account_pages(app: FastAPI, *, dashboard_enabled: bool) -> None:
    """Keep recovery and external membership available independently of the full Dashboard."""
    app.state.dashboard_enabled = dashboard_enabled
    app.add_api_route("/dashboard/reset", account_page, include_in_schema=False)
    if not dashboard_enabled:
        app.add_api_route("/dashboard/organizations", account_page, include_in_schema=False)
        app.add_api_route(
            "/dashboard/static/account.js",
            lambda: FileResponse(Path(__file__).parent / "static/account.js", headers={"Cache-Control": "no-cache"}),
            include_in_schema=False,
        )


def mount_dashboard(app: FastAPI) -> None:
    from powercontext.server.dashboard.routes import router
    from powercontext.server.dashboard.sharing import sharing_options

    app.mount(
        "/dashboard/static", _DashboardStaticFiles(directory=Path(__file__).parent / "static"), name="dashboard-static"
    )
    app.add_api_route("/dashboard/login", login, include_in_schema=False)
    app.add_api_route("/dashboard/logout", logout, methods=["POST"], include_in_schema=False)
    mount_account_pages(app, dashboard_enabled=True)
    app.add_api_route("/dashboard/sharing/options", sharing_options, include_in_schema=False)
    for page in ("join", "account", "sharing"):
        app.add_api_route(f"/dashboard/{page}", account_page, include_in_schema=False)
    app.add_api_route("/dashboard/join", invitation_details, methods=["POST"], include_in_schema=False)
    app.add_api_route(
        "/dashboard/session", save_session, methods=["POST"], include_in_schema=False, response_model=None
    )
    app.add_api_route("/dashboard/plugins/_client.js", plugin_client, include_in_schema=False)
    app.add_api_route("/dashboard/plugins/{name}/ui/{path:path}", plugin_asset, include_in_schema=False)
    app.add_api_route(
        "/dashboard/plugins/{name}/api/{path:path}",
        plugin_forward,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        include_in_schema=False,
        response_model=None,
    )
    for artifacts_path in (
        "/dashboard/plugins/{name}/artifacts/{scope_id}",
        "/dashboard/plugins/{name}/artifacts/{scope_id}/{path:path}",
    ):
        app.add_api_route(
            artifacts_path,
            plugin_artifacts,
            methods=["GET", "POST", "PUT"],
            include_in_schema=False,
            response_model=None,
        )
    app.add_api_route("/dashboard/plugins/{name}", plugin_page, include_in_schema=False, response_model=None)
    app.include_router(router, prefix="/dashboard", include_in_schema=False)
    app.add_api_route("/", lambda: RedirectResponse("/dashboard/home"), include_in_schema=False)
