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

"""Create and verify the canonical #2739 source snapshot and final delivery seal."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, cast

if __package__ in {None, ""}:  # allow direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "probes"

from .fixture_codec import dump_json

TASK_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
SNAPSHOT_PATH = REPO_ROOT / "rust" / "unicode-contract" / "evidence" / "snapshot.json"
SNAPSHOT_RELATIVE_PATH = SNAPSHOT_PATH.relative_to(REPO_ROOT).as_posix()
CONTRACT_VERSION = "2026-11-22.1"
CONTRACT_SHA256 = "bfb6df8f25df322197e946e4cae6ee7709cc5614c932f1e3ae56031ac37b9545"
PENDING_SNAPSHOT_ID = "PENDING"
CANONICALIZATION = (
    "UTF-8 JSON; sort_keys=true; separators=(',', ':'); ensure_ascii=false; allow_nan=false; "
    "SHA-256 over those exact bytes"
)
DELIVERY_PROJECTION = (
    "Generation hashes every report/evidence byte with PENDING in its binding fields. "
    "Verification replaces every UTF-8 occurrence of the actual snapshot_id with PENDING "
    "before recomputing these identities. All other bytes must remain unchanged."
)
ENVIRONMENT_KEYS = (
    "CI",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "NO_COLOR",
    "NUMBER_OF_PROCESSORS",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PYTHONHASHSEED",
    "PYTHONHOME",
    "PYTHONIOENCODING",
    "PYTHONPATH",
    "PYTHONUTF8",
    "PYTHONDONTWRITEBYTECODE",
    "SYSTEMROOT",
    "TERM",
    "UV_CACHE_DIR",
    "UV_PROJECT_ENVIRONMENT",
    "UV_PYTHON",
    "VIRTUAL_ENV",
    "WINDIR",
)
INPUT_PATHS = (
    ".gitattributes",
    ".gitignore",
    ".licenserc.yaml",
    ".pre-commit-config.yaml",
    "pyproject.toml",
    "tox.ini",
    "uv.lock",
    "src/powercontext/__init__.py",
    "src/powercontext/builtin/artifacts/__init__.py",
    "src/powercontext/builtin/artifacts/search.py",
    "src/powercontext/builtin/artifacts/topic_memory/__init__.py",
    "src/powercontext/builtin/artifacts/topic_memory/chunking.py",
    "src/powercontext/builtin/artifacts/topic_memory/models.py",
    "rust/tasks/unicode-contract/PORT-PLAN.md",
    "rust/tasks/unicode-contract/DECISIONS.md",
    "rust/tasks/unicode-contract/PORT-STATUS.md",
)


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: object) -> str:
    return sha256(canonical_bytes(value))


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def run_git(arguments: list[str], *, check: bool = True) -> bytes:
    completed = subprocess.run(  # noqa: S603 - fixed git argv, no shell
        ["git", *arguments],  # noqa: S607 - resolved via PATH deliberately
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
        timeout=120,
    )
    if check and completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        message = f"git {' '.join(arguments)} failed ({completed.returncode}): {detail}"
        raise RuntimeError(message)
    return completed.stdout


def path_label(path: Path) -> str:
    # abspath preserves a repository symlink's own path; resolve() would incorrectly label
    # an untracked symlink by its target.
    absolute = Path(os.path.abspath(path))
    try:
        return absolute.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        # Interpreter and virtualenv inputs can legitimately be outside the repository.
        return absolute.as_posix()


def input_path(record: dict[str, Any]) -> Path:
    path = Path(record["path"])
    return path if path.is_absolute() else REPO_ROOT / path


def identity_from_bytes(path: Path, raw: bytes) -> dict[str, Any]:
    return {
        "path": path_label(path),
        "bytes": len(raw),
        "sha256": sha256(raw),
        "lf_bytes": len(raw.replace(b"\r\n", b"\n")),
        "lf_sha256": sha256(raw.replace(b"\r\n", b"\n")),
    }


def file_identity(path: Path) -> dict[str, Any]:
    return identity_from_bytes(path, path.read_bytes())


def sanitized_repository_identity() -> str:
    raw = run_git(["config", "--get", "remote.origin.url"], check=False).decode("utf-8").strip()
    if not raw:
        return "oceanbase/powercontext"
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme in {"http", "https"}:
        host = parsed.hostname or ""
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    if "@" in raw and ":" in raw:
        return raw.split("@", 1)[1]
    return raw


def untracked_files() -> list[dict[str, Any]]:
    output = run_git(["ls-files", "--others", "--exclude-standard", "-z"])
    records: list[dict[str, Any]] = []
    for raw_path in output.split(b"\0"):
        if not raw_path:
            continue
        path = REPO_ROOT / os.fsdecode(raw_path)
        relative = path_label(path)
        mode = path.lstat().st_mode
        if relative == SNAPSHOT_RELATIVE_PATH:
            # A document cannot contain its own raw-byte hash. Preserve its path/type/mode and
            # verify its content through snapshot_id and delivery_sha256 instead.
            records.append({
                "path": relative,
                "type": "self_referential_snapshot",
                "mode": "100755" if mode & 0o111 else "100644",
                "filesystem_mode": oct(stat.S_IMODE(mode)),
                "raw_sha256": None,
                "reason": "own raw hash is impossible; canonical ID and delivery seal bind this document",
            })
            continue
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            records.append({
                "path": relative,
                "type": "symlink",
                "mode": "120000",
                "target": target,
                "target_sha256": sha256(os.fsencode(target)),
            })
            continue
        raw = path.read_bytes()
        records.append({
            "path": relative,
            "type": "file",
            "mode": "100755" if mode & 0o111 else "100644",
            "filesystem_mode": oct(stat.S_IMODE(mode)),
            "bytes": len(raw),
            "sha256": sha256(raw),
            "lf_bytes": len(raw.replace(b"\r\n", b"\n")),
            "lf_sha256": sha256(raw.replace(b"\r\n", b"\n")),
        })
    return sorted(records, key=lambda record: record["path"])


def submodules() -> dict[str, Any]:
    raw_status = run_git(["submodule", "status", "--recursive"], check=False)
    gitlinks: list[dict[str, Any]] = []
    for entry in run_git(["ls-files", "--stage", "-z"]).split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, expected_commit, _stage = metadata.split(b" ", 2)
        if mode != b"160000":
            continue
        path = os.fsdecode(raw_path)
        actual = run_git(["-C", path, "rev-parse", "HEAD"], check=False).decode("utf-8").strip()
        status = run_git(["submodule", "status", "--", path], check=False).decode("utf-8").strip()
        gitlinks.append({
            "path": path,
            "gitlink_commit": expected_commit.decode("ascii"),
            "actual_commit": actual or None,
            "status": status or None,
        })
    return {
        "status_raw": raw_status.decode("utf-8", errors="replace"),
        "status_sha256": sha256(raw_status),
        "gitlinks": sorted(gitlinks, key=lambda item: item["path"]),
    }


def tool_version(name: str) -> dict[str, Any]:
    executable = shutil.which(name)
    if executable is None:
        return {"available": False, "path": None, "version": None}
    resolved = str(Path(executable).resolve())
    completed = subprocess.run(  # noqa: S603 - resolved executable, fixed argv, no shell
        [resolved, "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    return {
        "available": True,
        "path": resolved,
        "exit_code": completed.returncode,
        "version": (completed.stdout or completed.stderr).strip(),
    }


def installed_dependencies() -> list[dict[str, str]]:
    packages: list[dict[str, str]] = []
    for distribution in importlib.metadata.distributions():
        name = distribution.metadata["Name"]
        if isinstance(name, str) and name:
            packages.append({"name": name, "version": distribution.version})
    return sorted(packages, key=lambda package: (package["name"].lower(), package["name"]))


def input_files() -> list[dict[str, Any]]:
    paths = [REPO_ROOT / path for path in INPUT_PATHS]
    paths.extend((REPO_ROOT / "src/powercontext/builtin/artifacts/topic_memory").glob("*.py"))
    paths.extend(sorted((TASK_ROOT / "probes").glob("*.py")))
    paths.extend(sorted((TASK_ROOT / "tests").glob("*.py")))
    paths.append(TASK_ROOT / "fixtures" / "cases.json")
    unique = {os.path.normcase(os.path.abspath(path)): path for path in paths}
    return [file_identity(path) for path in sorted(unique.values(), key=path_label)]


def append_runtime_path(paths: list[tuple[str | Path, str]], raw_path: object, role: str) -> None:
    if isinstance(raw_path, (str, Path)) and str(raw_path):
        paths.append((raw_path, role))


def jieba_package_paths(raw_path: object) -> list[Path]:
    if not isinstance(raw_path, str):
        return []
    package_root = Path(raw_path).parent
    if not package_root.is_dir():
        return []
    return [
        path
        for path in package_root.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.relative_to(package_root).parts
        and path.suffix not in {".pyc", ".pyo"}
    ]


def evidence_runtime_paths(evidence_path: Path) -> list[tuple[str | Path, str]]:
    evidence = read_document(evidence_path)
    environment = evidence.get("environment", {})
    sources = evidence.get("sources", {})
    if not isinstance(environment, dict) or not isinstance(sources, dict):
        return []
    paths: list[tuple[str | Path, str]] = []
    executable = environment.get("executable")
    append_runtime_path(paths, executable, "matrix_interpreter")
    if isinstance(executable, str):
        config = Path(executable).resolve().parent.parent / "pyvenv.cfg"
        if config.is_file():
            append_runtime_path(paths, config, "matrix_pyvenv")
    for key in ("powercontext_file", "search_file", "chunking_file"):
        append_runtime_path(paths, sources.get(key), f"evidence_source:{key}")
    jieba_file = sources.get("jieba_file")
    append_runtime_path(paths, jieba_file, "jieba_module")
    append_runtime_path(paths, sources.get("jieba_dictionary_file"), "jieba_dictionary")
    for path in jieba_package_paths(jieba_file):
        append_runtime_path(paths, path, "jieba_package_file")
    return paths


def recorded_runtime_inputs() -> list[dict[str, Any]]:
    """Hash external interpreter, Jieba package and dictionary inputs named by evidence."""
    roles_by_path: dict[str, set[str]] = {}
    paths_by_key: dict[str, Path] = {}

    def add(raw_path: str | Path, role: str) -> None:
        path = Path(raw_path)
        key = os.path.normcase(os.path.abspath(path))
        paths_by_key.setdefault(key, path)
        roles_by_path.setdefault(key, set()).add(role)

    add(sys.executable, "snapshot_generator_executable")
    pyvenv = Path(sys.prefix) / "pyvenv.cfg"
    if pyvenv.is_file():
        add(pyvenv, "snapshot_generator_pyvenv")
    for evidence_path in sorted((TASK_ROOT / "evidence").glob("cpython-*.json")):
        for raw_path, role in evidence_runtime_paths(evidence_path):
            add(raw_path, role)

    records: list[dict[str, Any]] = []
    for key in sorted(roles_by_path):
        identity = file_identity(paths_by_key[key])
        identity["roles"] = sorted(roles_by_path[key])
        records.append(identity)
    return records


def recorded_dependency_resolutions() -> list[dict[str, Any]]:
    matrix_path = TASK_ROOT / "evidence" / "matrix.json"
    if not matrix_path.is_file():
        return []
    matrix = read_document(matrix_path)
    commands = matrix.get("commands", [])
    require(isinstance(commands, list), "matrix commands must be a list")
    resolutions: list[dict[str, Any]] = []
    for command in commands:
        if not isinstance(command, dict) or command.get("purpose") != "dependency_resolution":
            continue
        require(command.get("exit_code") == 0, "cannot snapshot a failed dependency resolution command")
        packages = json.loads(command["stdout"])
        require(isinstance(packages, list), "uv pip list --format=json must produce a list")
        simplified = [
            {"name": package["name"], "version": package["version"]}
            for package in packages
            if isinstance(package, dict)
        ]
        require(len(simplified) == len(packages), "unexpected uv dependency record")
        resolutions.append({
            "requested_python": command.get("requested_python"),
            "packages": sorted(simplified, key=lambda package: (package["name"].lower(), package["name"])),
        })
    return resolutions


def git_state() -> dict[str, Any]:
    snapshot_rel = SNAPSHOT_PATH.relative_to(REPO_ROOT).as_posix()
    pathspec = ["--", ".", f":(exclude){snapshot_rel}"]
    status = run_git(["status", "--porcelain=v2", "--untracked-files=all", *pathspec])
    cached = run_git(["diff", "--cached", "--binary", "--no-ext-diff", "HEAD", *pathspec])
    worktree = run_git(["diff", "--binary", "--no-ext-diff", *pathspec])
    return {
        "status_command": ["git", "status", "--porcelain=v2", "--untracked-files=all", *pathspec],
        "status_porcelain_v2": status.decode("utf-8"),
        "status_sha256": sha256(status),
        "diff_cached": {
            "command": ["git", "diff", "--cached", "--binary", "--no-ext-diff", "HEAD", *pathspec],
            "bytes": len(cached),
            "sha256": sha256(cached),
        },
        "diff_worktree": {
            "command": ["git", "diff", "--binary", "--no-ext-diff", *pathspec],
            "bytes": len(worktree),
            "sha256": sha256(worktree),
        },
    }


def collect_manifest() -> dict[str, Any]:
    executable = Path(sys.executable).resolve()
    environment = {key: os.environ.get(key) for key in ENVIRONMENT_KEYS}
    return {
        "contract_id": "PC-RUST-2739",
        "contract_version": CONTRACT_VERSION,
        "contract_content_sha256": CONTRACT_SHA256,
        "repository": {
            "identity": sanitized_repository_identity(),
            "head": run_git(["rev-parse", "HEAD"]).decode("ascii").strip(),
            "worktree": str(REPO_ROOT),
            "platform": platform.platform(),
            "machine": platform.machine(),
        },
        "git": {
            **git_state(),
            "phase": (
                "snapshot ID is computed while report/evidence binding fields contain PENDING; "
                "the final delivery seal covers their actual-ID bytes and final raw Git state"
            ),
            "untracked_files": untracked_files(),
            "untracked_self_exclusion": SNAPSHOT_RELATIVE_PATH,
            "submodules": submodules(),
        },
        "environment": {
            "whitelist": list(ENVIRONMENT_KEYS),
            "values": environment,
            "python": sys.version,
            "python_info": list(sys.version_info[:5]),
            "executable": str(executable),
            "recorded_runtime_inputs": recorded_runtime_inputs(),
        },
        "dependencies": {
            "resolution": "importlib.metadata in the generator environment and uv pip list for each matrix interpreter",
            "generator_installed": installed_dependencies(),
            "matrix": recorded_dependency_resolutions(),
        },
        "compilers": {
            "native_build_or_execution": "NOT_RUN",
            "git": tool_version("git"),
            "uv": tool_version("uv"),
            "cargo": tool_version("cargo"),
            "rustc": tool_version("rustc"),
            "gcc": tool_version("gcc"),
            "clang": tool_version("clang"),
            "cl": tool_version("cl"),
        },
        "input_files": input_files(),
        "delivery_at_id": {
            "placeholder": PENDING_SNAPSHOT_ID,
            "projection": DELIVERY_PROJECTION,
            "files": delivery_files(),
        },
    }


def delivery_files() -> dict[str, dict[str, Any]]:
    evidence_root = TASK_ROOT / "evidence"
    paths = sorted(path for path in evidence_root.rglob("*") if path.is_file())
    paths.extend((TASK_ROOT / "REPORT.md", TASK_ROOT / "README.md"))
    identities: dict[str, dict[str, Any]] = {}
    for path in paths:
        if path.resolve() == SNAPSHOT_PATH:
            continue
        identity = file_identity(path)
        identities[identity["path"]] = identity
    return dict(sorted(identities.items()))


def read_document(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        message = f"expected a JSON object: {path}"
        raise TypeError(message)
    return document


def snapshot_id_from(document: dict[str, Any]) -> str:
    value = document.get("snapshot_id")
    if not isinstance(value, str) or not value:
        message = "snapshot_id must be a non-empty string"
        raise TypeError(message)
    return value


def upsert_markdown_snapshot(path: Path, snapshot_id: str, detail: str = "") -> None:
    raw = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw else "\n"
    lines = raw.decode("utf-8").splitlines()
    for index, existing in enumerate(lines):
        if existing.removeprefix("- ").startswith("Snapshot ID:"):
            prefix = "- " if existing.startswith("- ") else ""
            lines[index] = (
                f"{prefix}Snapshot ID: `{snapshot_id}`; manifest: "
                f"[`evidence/snapshot.json`](evidence/snapshot.json).{detail}"
            )
            break
    else:
        for index, existing in enumerate(lines):
            if existing.removeprefix("- ").startswith("Contract:"):
                prefix = "- " if existing.startswith("- ") else ""
                lines.insert(
                    index + 1,
                    f"{prefix}Snapshot ID: `{snapshot_id}`; manifest: "
                    f"[`evidence/snapshot.json`](evidence/snapshot.json).{detail}",
                )
                break
        else:
            lines.insert(
                0, f"Snapshot ID: `{snapshot_id}`; manifest: [`evidence/snapshot.json`](evidence/snapshot.json)."
            )
    path.write_bytes((newline.join(lines) + newline).encode("utf-8"))


def update_evidence_bindings(snapshot_id: str) -> None:
    for evidence_path in sorted((TASK_ROOT / "evidence").rglob("*.json")):
        if evidence_path.resolve() == SNAPSHOT_PATH:
            continue
        evidence = read_document(evidence_path)
        evidence["snapshot_id"] = snapshot_id
        evidence["snapshot_manifest"] = "snapshot.json"
        dump_json(evidence_path, evidence)
    upsert_markdown_snapshot(TASK_ROOT / "REPORT.md", snapshot_id)
    upsert_markdown_snapshot(
        TASK_ROOT / "README.md",
        snapshot_id,
        " The manifest covers probe sources, fixtures, repository state, dependencies and the "
        "environment; its ID projection covers report/evidence content, and the separate delivery "
        "seal covers their final raw bytes and final Git state.",
    )


def generate() -> None:
    # Make every delivery file modified before capturing git status, so replacing PENDING with
    # the derived ID changes diff bytes but not the set of paths in porcelain status.
    update_evidence_bindings(PENDING_SNAPSHOT_ID)
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_PATH.touch(exist_ok=True)
    manifest = collect_manifest()
    snapshot_id = canonical_sha256(manifest)
    document = {
        "schema": "powercontext.unicode-contract.snapshot.v1",
        "snapshot_id": snapshot_id,
        "snapshot_id_algorithm": CANONICALIZATION,
        "manifest": manifest,
        "delivery": {"status": "PENDING_BINDING"},
    }
    dump_json(SNAPSHOT_PATH, document)
    print(f"generated snapshot_id={snapshot_id}")


def bind() -> None:
    document = read_document(SNAPSHOT_PATH)
    snapshot_id = snapshot_id_from(document)
    update_evidence_bindings(snapshot_id)
    print(f"bound report and evidence to snapshot_id={snapshot_id}")


def validate_bindings(snapshot_id: str) -> None:
    for evidence_path in sorted((TASK_ROOT / "evidence").rglob("*.json")):
        if evidence_path.resolve() == SNAPSHOT_PATH:
            continue
        evidence = read_document(evidence_path)
        require(
            evidence.get("snapshot_id") == snapshot_id and evidence.get("snapshot_manifest") == "snapshot.json",
            f"evidence is not bound to snapshot {snapshot_id}: {evidence_path.name}",
        )
    for markdown_path in (TASK_ROOT / "REPORT.md", TASK_ROOT / "README.md"):
        require(
            snapshot_id in markdown_path.read_text(encoding="utf-8"),
            f"report does not reference snapshot {snapshot_id}: {markdown_path.name}",
        )


def verify_recorded_file(item: dict[str, Any]) -> None:
    path = input_path(item)
    require(path.is_file(), f"recorded input is unavailable: {item['path']}")
    current = file_identity(path)
    if "roles" in item:
        current["roles"] = item["roles"]
    require(current == item, f"input identity changed: {item['path']}")


def verify_delivery_at_id(manifest: dict[str, Any], snapshot_id: str) -> None:
    record = manifest.get("delivery_at_id")
    require(isinstance(record, dict), "manifest must contain delivery_at_id")
    record = cast(dict[str, Any], record)
    require(record.get("placeholder") == PENDING_SNAPSHOT_ID, "unexpected delivery binding placeholder")
    require(record.get("projection") == DELIVERY_PROJECTION, "delivery projection algorithm changed")
    expected_files = record.get("files")
    require(isinstance(expected_files, dict), "delivery_at_id.files must be an object")
    expected_files = cast(dict[str, Any], expected_files)
    current_files = delivery_files()
    require(
        set(expected_files) == set(current_files),
        "report/evidence file set changed after snapshot generation",
    )
    encoded_id = snapshot_id.encode("utf-8")
    encoded_placeholder = PENDING_SNAPSHOT_ID.encode("ascii")
    for relative, expected in expected_files.items():
        path = REPO_ROOT / relative
        require(path.is_file(), f"delivery file disappeared: {relative}")
        projected = path.read_bytes().replace(encoded_id, encoded_placeholder)
        actual = identity_from_bytes(path, projected)
        require(actual == expected, f"report/evidence content changed beyond its ID binding: {relative}")


def verify_manifest(document: dict[str, Any]) -> tuple[dict[str, Any], str]:
    snapshot_id = snapshot_id_from(document)
    manifest = document.get("manifest")
    require(isinstance(manifest, dict), "snapshot manifest must be a JSON object")
    manifest = cast(dict[str, Any], manifest)
    require(
        document.get("snapshot_id_algorithm") == CANONICALIZATION,
        "snapshot_id algorithm description does not match the implementation",
    )
    require(
        snapshot_id == canonical_sha256(manifest),
        "snapshot_id does not match canonical manifest bytes",
    )
    require(
        manifest.get("contract_id") == "PC-RUST-2739"
        and manifest.get("contract_version") == CONTRACT_VERSION
        and manifest.get("contract_content_sha256") == CONTRACT_SHA256,
        "contract identity does not match #2739",
    )
    repository = manifest["repository"]
    require(
        repository["head"] == run_git(["rev-parse", "HEAD"]).decode("ascii").strip(),
        "HEAD changed after snapshot generation",
    )
    require(
        repository["identity"] == sanitized_repository_identity(),
        "repository remote identity changed after snapshot generation",
    )
    for item in manifest["input_files"]:
        verify_recorded_file(item)
    for item in manifest["environment"]["recorded_runtime_inputs"]:
        verify_recorded_file(item)

    current_git = git_state()
    generated_git = manifest["git"]
    for key in ("status_porcelain_v2", "status_sha256", "diff_cached"):
        require(
            current_git[key] == generated_git[key],
            f"Git {key} changed after snapshot generation; regenerate the snapshot",
        )
    require(
        untracked_files() == generated_git["untracked_files"],
        "untracked file set or raw identity changed after snapshot generation",
    )
    require(
        submodules() == generated_git["submodules"],
        "submodule gitlink, status, or actual commit changed after snapshot generation",
    )
    verify_delivery_at_id(manifest, snapshot_id)
    return manifest, snapshot_id


def seal() -> None:
    document = read_document(SNAPSHOT_PATH)
    _manifest, snapshot_id = verify_manifest(document)
    validate_bindings(snapshot_id)
    delivery = {
        "status": "SEALED",
        "snapshot_id": snapshot_id,
        "algorithm": "SHA-256 over each final raw file and canonical JSON of this delivery object",
        "files": delivery_files(),
        "repository": git_state(),
        "submodules": submodules(),
    }
    document["delivery"] = delivery
    document["delivery_sha256"] = canonical_sha256(delivery)
    dump_json(SNAPSHOT_PATH, document)
    print(f"sealed delivery_sha256={document['delivery_sha256']}")


def verify_delivery(document: dict[str, Any]) -> None:
    delivery = document.get("delivery")
    require(isinstance(delivery, dict), "delivery record must be a JSON object")
    delivery = cast(dict[str, Any], delivery)
    require(delivery.get("status") == "SEALED", "delivery is not sealed")
    require(delivery.get("snapshot_id") == document.get("snapshot_id"), "delivery is bound to another snapshot")
    delivery_sha256 = document.get("delivery_sha256")
    require(
        isinstance(delivery_sha256, str) and delivery_sha256 == canonical_sha256(delivery),
        "delivery_sha256 does not match canonical delivery bytes",
    )
    require(
        delivery["files"] == delivery_files(),
        "report/evidence file set or raw bytes changed after delivery seal",
    )
    require(
        delivery["repository"] == git_state(),
        "final Git status or raw diff hash changed after delivery seal",
    )
    require(
        delivery["submodules"] == submodules(),
        "submodule state changed after delivery seal",
    )


def verify() -> None:
    document = read_document(SNAPSHOT_PATH)
    manifest, snapshot_id = verify_manifest(document)
    verify_delivery(document)
    validate_bindings(snapshot_id)
    print(
        f"PASS snapshot_id={snapshot_id}; delivery_sha256={document['delivery_sha256']}; "
        f"input_files={len(manifest['input_files'])}; delivery_files={len(document['delivery']['files'])}"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("generate", "bind", "seal", "verify"))
    arguments = parser.parse_args()
    if arguments.command == "generate":
        generate()
    elif arguments.command == "bind":
        bind()
    elif arguments.command == "seal":
        seal()
    else:
        verify()


if __name__ == "__main__":
    main()
