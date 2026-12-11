#!/usr/bin/env python3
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

"""Resolve a published stable release before building or publishing its container."""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPOSITORY = "oceanbase/powercontext"


def check_publication_context(repository: str, event: str, ref: str, default_branch: str) -> None:
    """Only release events and explicit default-branch operations may publish."""
    if repository != REPOSITORY:
        message = "Only oceanbase/powercontext may publish production images"
        raise ValueError(message)
    if event == "workflow_dispatch" and ref != "refs/heads/" + default_branch:
        message = "Run manual publication from the default branch"
        raise ValueError(message)
    if event not in {"workflow_dispatch", "release"}:
        message = "Publication requires a verified Release or manual dispatch"
        raise ValueError(message)


def resolve_release(
    tag: str,
    expected_revision: str,
    get: Callable[[str], Any],
    *,
    publish: bool,
    repository: str,
    event: str,
    ref: str,
    default_branch: str,
    event_sha: str,
) -> dict[str, str]:
    """Reject unverified release identities and publication from development refs."""
    match = re.fullmatch(r"(?:powercontext-v|v)?([0-9]+\.[0-9]+\.[0-9]+)", tag)
    if match is None:
        message = "Select a stable published release tag"
        raise ValueError(message)
    if expected_revision and not re.fullmatch(r"[0-9a-f]{40}", expected_revision):
        message = "Expected source revision must be a full commit SHA"
        raise ValueError(message)
    if publish:
        check_publication_context(repository, event, ref, default_branch)
    quoted = urllib.parse.quote(tag, safe="")
    release = get("releases/tags/" + quoted)
    if release["tag_name"] != tag or release["draft"] or release["prerelease"] or not release["published_at"]:
        message = "Select an existing published stable Release"
        raise ValueError(message)
    revision = get("commits/" + urllib.parse.quote("refs/tags/" + tag, safe=""))["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        message = "Release tag did not resolve to a commit"
        raise ValueError(message)
    if expected_revision and revision != expected_revision:
        message = "Release tag moved from the verified source revision"
        raise ValueError(message)
    if publish and event == "release" and revision != event_sha:
        message = "Release tag moved since the publication event"
        raise ValueError(message)
    return {"version": match.group(1), "source_sha": revision, "image_tag": f"{match.group(1)}-{revision[:12]}"}


def main() -> None:
    """Use the workflow environment without displaying credentials."""

    def get(path: str) -> Any:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{REPOSITORY}/{path}",
            headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed GitHub HTTPS endpoint
            return json.load(response)

    result = resolve_release(
        os.environ["RELEASE_TAG"],
        os.environ.get("RELEASE_SOURCE_REVISION", ""),
        get,
        publish=os.environ["PUBLISH_IMAGE"] == "true",
        repository=os.environ["GITHUB_REPOSITORY"],
        event=os.environ["GITHUB_EVENT_NAME"],
        ref=os.environ["GITHUB_REF"],
        default_branch=os.environ["DEFAULT_BRANCH"],
        event_sha=os.environ["GITHUB_SHA"],
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for key, value in result.items():
            output.write(f"{key}={value}\n")


if __name__ == "__main__":
    main()
