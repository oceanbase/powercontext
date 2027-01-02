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
import os
import shutil
import subprocess
import sys
from pathlib import Path

import ci_docker_smoke
import pytest
import yaml
from ci_docker_release import REPOSITORY, resolve_release

SHA = "a" * 40
ROOT = Path(__file__).parents[1]


def resolve(*, tag="powercontext-v1.6.2", release=None, revision=SHA, expected=SHA, **context):
    metadata = {"tag_name": tag, "draft": False, "prerelease": False, "published_at": "2026-12-07"}
    metadata.update(release or {})
    settings = {
        "publish": True,
        "repository": REPOSITORY,
        "event": "workflow_dispatch",
        "ref": "refs/heads/master",
        "default_branch": "master",
        "event_sha": SHA,
    }
    settings.update(context)
    return resolve_release(
        tag, expected, lambda path: metadata if path.startswith("releases/") else {"sha": revision}, **settings
    )


@pytest.mark.parametrize("tag", ["powercontext-v1.6.2", "v1.6.2", "1.6.2"])
def test_resolves_stable_release_identity(tag):
    assert resolve(tag=tag) == {"version": "1.6.2", "source_sha": SHA, "image_tag": "1.6.2-" + SHA[:12]}


@pytest.mark.parametrize("tag", ["master", "powercontext-v1.6.2rc1", "powercontext-v1.6.2;echo bad"])
def test_rejects_nonrelease_tags(tag):
    with pytest.raises(ValueError, match="stable"):
        resolve(tag=tag)


@pytest.mark.parametrize(
    "metadata", [{"draft": True}, {"prerelease": True}, {"published_at": None}, {"tag_name": "powercontext-v1.6.3"}]
)
def test_rejects_unpublished_or_wrong_release(metadata):
    with pytest.raises(ValueError, match="published stable"):
        resolve(release=metadata)


@pytest.mark.parametrize(
    "changes",
    [{"revision": "b" * 40}, {"expected": "short"}, {"revision": "short"}, {"event": "release", "event_sha": "b" * 40}],
)
def test_rejects_invalid_or_moved_source(changes):
    with pytest.raises(ValueError):
        resolve(**changes)


@pytest.mark.parametrize(
    "changes", [{"repository": "example/powercontext"}, {"ref": "refs/heads/feature"}, {"event": "push"}]
)
def test_rejects_publication_outside_release_or_default_branch(changes):
    with pytest.raises(ValueError):
        resolve(**changes)


def test_dry_run_can_validate_a_fork_branch_without_publication():
    assert resolve(publish=False, repository="example/powercontext", ref="refs/heads/feature")["source_sha"] == SHA


def test_automatic_release_accepts_the_verified_tag_commit():
    assert resolve(event="release", ref="refs/tags/powercontext-v1.6.2")["source_sha"] == SHA


@pytest.fixture
def run_publisher(tmp_path):
    executable = tmp_path / "docker"
    executable.write_text(
        f"#!{sys.executable}\n"
        + r"""import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["COMMAND_LOG"], "a") as output:
    output.write(json.dumps(args) + "\n")
if args[:2] == ["image", "inspect"]:
    arch = args[2].rsplit("-", 1)[-1]
    if args[-1] == "{{.Architecture}}": print(arch)
    elif "image.version" in args[-1]: print("wrong" if os.environ.get("BAD_ARM") and arch == "arm64" else "1.6.2")
    else: print(os.environ["SOURCE_SHA"])
elif args[:3] == ["buildx", "imagetools", "inspect"]:
    print(json.dumps({"manifests": [{"platform": {"os": "linux", "architecture": a}} for a in ["amd64", "arm64"]]}))
if args[:1] == ["push"] and os.environ.get("FAIL_QUAY") and args[1].startswith("quay.io/"):
    sys.exit(1)
"""
    )
    executable.chmod(0o755)
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish-docker.yml").read_text())
    step = workflow["jobs"]["publish"]["steps"][-1]["run"]
    bash = shutil.which("bash")
    assert bash is not None

    def run(latest=False, **extra):
        log = tmp_path / "commands.jsonl"
        log.write_text("")
        result = subprocess.run(
            [bash, "-c", step],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                "COMMAND_LOG": str(log),
                "VERSION": "1.6.2",
                "SOURCE_SHA": SHA,
                "IMAGE_TAG": "1.6.2-" + SHA[:12],
                "PROMOTE_LATEST": str(latest).lower(),
                "DOCKER_PUSH_BASE": "oceanbase",
                "QUAY_IO_PUSH_BASE": "oceanbase",
                "GHCR_OWNER": "OceanBase",
                "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
                **extra,
            },
        )
        return result, [json.loads(line) for line in log.read_text().splitlines()]

    return run


@pytest.mark.parametrize("latest", [False, True])
def test_publishes_tested_archives_to_three_registries_without_rebuilding(run_publisher, latest):
    result, commands = run_publisher(latest)
    assert result.returncode == 0, result.stderr
    assert [c[2] for c in commands if c[:2] == ["load", "--input"]] == [
        "images/amd64/image.tar",
        "images/arm64/image.tar",
    ]
    assert len([c for c in commands if c[0] == "push"]) == 6
    creates = [c for c in commands if c[:3] == ["buildx", "imagetools", "create"]]
    assert len(creates) == (6 if latest else 3)
    assert sum(any(arg.endswith(":latest") for arg in c) for c in creates) == (3 if latest else 0)
    assert not any(c[:2] == ["buildx", "build"] for c in commands)
    assert any("ghcr.io/oceanbase/powercontext:1.6.2" in c for c in creates)


def test_rejects_wrong_archive_before_any_registry_push(run_publisher):
    result, commands = run_publisher(BAD_ARM="true")
    assert result.returncode != 0
    assert not any(c[0] in {"tag", "push"} for c in commands)


def test_registry_failure_does_not_promote_latest(run_publisher):
    result, commands = run_publisher(True, FAIL_QUAY="true")
    assert result.returncode != 0
    assert not any(any(arg.endswith(":latest") for arg in c) for c in commands)


def test_release_publication_waits_for_acceptance_and_dry_run_has_no_login_job():
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]["publish-docker"]
    assert {"release-verify", "gateway-release-verify"} <= set(release["needs"])
    assert "skip_upgrade_acceptance != true" in release["if"]
    assert "prerelease == 'false'" in release["if"]
    assert release["with"]["latest"] is False
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish-docker.yml").read_text())
    assert "inputs.publish" in workflow["jobs"]["publish"]["if"]
    assert set(workflow["jobs"]["publish"]["needs"]) == {"resolve", "build"}
    build = yaml.safe_load((ROOT / ".github/workflows/build-docker.yml").read_text())
    assert not any("login-action" in s.get("uses", "") for s in build["jobs"]["build"]["steps"])


def test_license_acceptance_uses_the_selected_release_declaration(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[project]\nlicense-files = ["LICENSE", "LICENSES/*"]\n')
    (tmp_path / "LICENSE").write_text("release license")
    (tmp_path / "LICENSES").mkdir()
    (tmp_path / "LICENSES/notice.txt").write_text("release third-party notice")
    installed = {"files": ["LICENSE", "LICENSES/notice.txt"], "metadata": ["LICENSE", "LICENSES/notice.txt"]}
    monkeypatch.setattr(
        ci_docker_smoke, "docker", lambda *args: subprocess.CompletedProcess(args, 0, stdout=json.dumps(installed))
    )
    ci_docker_smoke.verify_license_files("release-image", tmp_path)
    installed["files"] = ["LICENSE"]
    with pytest.raises(AssertionError, match="Installed license files differ"):
        ci_docker_smoke.verify_license_files("release-image", tmp_path)
