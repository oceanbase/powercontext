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

"""Saved bilingual evidence must replay across checkout and locale settings."""

from __future__ import annotations

import json
import locale
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from evaluation.memory.topic_evidence.report import fingerprint

REPO = Path(__file__).resolve().parents[2]
SUITE = Path("evaluation/memory/topic_evidence")
SAVED = REPO / SUITE / "runs/acceptance-20261224"


def report_cli(root: Path, *, ascii_locale: bool = False) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(REPO / "src"), str(REPO)))}
    command = [sys.executable]
    if ascii_locale:
        env.update(LC_ALL=locale.setlocale(locale.LC_CTYPE), PYTHONCOERCECLOCALE="0", PYTHONUTF8="0")
        # Verify a real non-UTF-8 default before exercising both bilingual cases reads.
        command += [
            "-X",
            "utf8=0",
            "-c",
            "import codecs, io, locale, sys; "
            "locale.setlocale(locale.LC_CTYPE, 'C'); "
            "assert not sys.flags.utf8_mode; "
            "assert codecs.lookup(io.TextIOWrapper(io.BytesIO()).encoding).name == 'ascii'; "
            "from evaluation.memory.topic_evidence.report import main; main()",
        ]
    else:
        command += ["-m", "evaluation.memory.topic_evidence.report"]
    return subprocess.run(
        [*command, str(root)], cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8", check=False
    )


def test_automatic_crlf_checkout_preserves_saved_evidence(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shutil.copyfile(REPO / ".gitattributes", checkout / ".gitattributes")
    shutil.copytree(REPO / SUITE, checkout / SUITE, ignore=shutil.ignore_patterns("__pycache__"))
    artifacts = {
        p.relative_to(checkout): p.read_bytes()
        for p in (checkout / SUITE).rglob("*")
        if p.suffix in {".json", ".jsonl"}
    }
    # The control proves automatic conversion is active, not merely configured.
    control = checkout / "control.txt"
    control.write_bytes(b"one\ntwo\n")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)  # noqa: S607
    git = ["git", "-C", str(checkout), "-c", "core.autocrlf=true"]
    subprocess.run([*git, "add", "."], check=True, capture_output=True)
    for path in artifacts:
        (checkout / path).unlink()
    control.unlink()
    subprocess.run([*git, "checkout-index", "--all", "--force"], check=True, capture_output=True)
    assert control.read_bytes() == b"one\r\ntwo\r\n"
    assert all((checkout / p).read_bytes() == data for p, data in artifacts.items())
    root = checkout / SUITE / "runs/acceptance-20261224"
    result = report_cli(root)
    assert result.returncode == 0, result.stderr
    assert (root / "summary.json").read_bytes() == (SAVED / "summary.json").read_bytes()


@pytest.mark.skipif(sys.platform == "win32", reason="C-locale ASCII default is a POSIX regression environment")
@pytest.mark.parametrize("damage", [None, "changed-output", "mixed-baseline", "modified-v3"])
def test_non_utf8_default_replays_or_rejects_saved_run(tmp_path: Path, damage: str | None) -> None:
    root = tmp_path / "run"
    shutil.copytree(SAVED, root)
    if damage == "changed-output":
        path = root / "updated/observations.jsonl"
        path.write_bytes(b" " + path.read_bytes())
    elif damage == "mixed-baseline":
        for name in ("prompts.json", "manifest.json"):
            shutil.copyfile(root / "updated" / name, root / "baseline" / name)
    elif damage == "modified-v3":
        path = root / "baseline/prompts.json"
        prompts = json.loads(path.read_text(encoding="utf-8"))
        assert prompts["probe"]["version"].endswith(".v3")
        prompts["probe"]["instructions"] += " Changed instructions."
        path.write_text(json.dumps(prompts, ensure_ascii=False), encoding="utf-8")
        path = root / "baseline/manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["prompts_sha256"] = fingerprint(root / "baseline/prompts.json")
        path.write_text(json.dumps(manifest), encoding="utf-8")
    result = report_cli(root, ascii_locale=True)
    summary = json.loads((root / "summary.json").read_text(encoding="utf-8"))
    if damage is None:
        assert result.returncode == 0, result.stderr
        assert (root / "summary.json").read_bytes() == (SAVED / "summary.json").read_bytes()
        assert summary["semantic_review"]["baseline"]["missing_evidence_commentary"] == 8
        assert summary["semantic_review"]["updated"]["missing_evidence_commentary"] == 0
    else:
        assert result.returncode != 0
        assert summary["evidence_valid"] is False and summary["measured_acceptance"] is False
        expected = "stale-review" if damage == "changed-output" else "pinned-baseline-prompt-mismatch"
        assert summary["error"] == expected
