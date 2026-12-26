# Build the frozen reference core

Use this procedure before the frozen diff, task gate or official tool workflow. The experiment is built from
the PR checkout; the core wheel used by both Python environments is built from the fixed reference commit.
Building the core from the PR checkout changes its VCS-derived version and fails the existing runtime check.

The source revision is `1840db817ac6e3f39ce7645c89733648e8892419`. The recorded distribution version is
`1.5.3.dev249+g1840db817`. Both remain part of this experiment's frozen identity.

## Export and build

Set `REPO` to the absolute PR checkout path and set the writable build/cache variables from README.
`PC_TOPIC_RUN_ROOT` must be outside the checkout. Start with a fresh `frozen-core-build` directory.
The local repository must contain the fixed commit; a shallow PR checkout may need its history fetched first.

```bash
set -eu
TASK="$REPO/rust/topic-chunk-rs"
CORE_REV=1840db817ac6e3f39ce7645c89733648e8892419
CORE_BUILD="$PC_TOPIC_RUN_ROOT/frozen-core-build"
mkdir "$CORE_BUILD"
CORE_SOURCE="$CORE_BUILD/source"
CORE_WHEELS="$CORE_BUILD/wheels"
mkdir "$CORE_SOURCE" "$CORE_WHEELS"
git -C "$REPO" cat-file -e "$CORE_REV^{commit}"
git -C "$REPO" archive --format=tar --output "$CORE_BUILD/source.tar" "$CORE_REV"
tar -xf "$CORE_BUILD/source.tar" -C "$CORE_SOURCE"
python3 - "$TASK" "$CORE_SOURCE" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

task, source = map(Path, sys.argv[1:])
manifest = json.loads((task / "corpus/manifest.json").read_text())
for relative, expected in manifest["reference"].items():
    if not relative.startswith("rust/"):
        if hashlib.sha256((source / relative).read_bytes()).hexdigest() != expected:
            raise SystemExit(f"Frozen core source mismatch: {relative}")
print("Frozen core source and lock fingerprints match")
PY
CORE_VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["runtime"]["powercontext"])' "$TASK/corpus/manifest.json")"
SETUPTOOLS_SCM_PRETEND_VERSION="$CORE_VERSION" \
  uv build --wheel "$CORE_SOURCE" --out-dir "$CORE_WHEELS"
CORE_WHEEL="$CORE_WHEELS/powercontext-$CORE_VERSION-py3-none-any.whl"
python3 - "$TASK" "$CORE_WHEEL" <<'PY'
import hashlib
import json
import sys
from email import message_from_bytes
from pathlib import Path
from zipfile import ZipFile

task, wheel = map(Path, sys.argv[1:])
manifest = json.loads((task / "corpus/manifest.json").read_text())
with ZipFile(wheel) as archive:
    metadata_names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
    if len(metadata_names) != 1:
        raise SystemExit("Expected one core distribution")
    metadata = message_from_bytes(archive.read(metadata_names[0]))
    if metadata["Name"] != "powercontext" or metadata["Version"] != manifest["runtime"]["powercontext"]:
        raise SystemExit("Frozen core distribution identity mismatch")
    for relative, expected in manifest["runtime"]["installed_core_sources"].items():
        member = Path(relative).relative_to("src").as_posix()
        if hashlib.sha256(archive.read(member)).hexdigest() != expected:
            raise SystemExit(f"Frozen wheel source mismatch: {member}")
print(json.dumps({"version": metadata["Version"], "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}))
PY
```

The command-scoped `SETUPTOOLS_SCM_PRETEND_VERSION` supplies the recorded version to Hatch VCS because
the Git archive has no VCS metadata. The exported source is still the exact fixed commit and is checked before
building. This avoids dependence on checkout dirtiness, later tags or Git abbreviation settings. Do not apply
this override to a core built from the current PR or another revision.

The verification establishes the recorded distribution version and reference module bytes. Archive the new
wheel's actual SHA-256 with the run; identical wheel container bytes to the original build are not required.
The runtime identity, frozen reference fingerprints and golden remain unchanged. The manifest
tracks the reviewed harness bytes; changing the recorder requires a reviewed harness-fingerprint update,
not rerecording the business oracle.

## Prepare the frozen replay layout

The launcher derives its reference root from the directory containing the experiment. Installing the frozen
wheel alone does not redirect those reads. Run frozen acceptance from the following composite layout, not
from the outer PR or merged checkout:

```text
frozen-core-build/source/
  src/, tests/, configuration, uv.lock  # exact 1840db817 export
  rust/topic-chunk-rs/                  # current candidate source tree
```

After building the core above, copy the candidate into the exported tree. This includes tracked and non-ignored
untracked experiment files, so a local uncommitted fix can also be tested. Deleted files and ignored build
artifacts are excluded. The snapshot records HEAD, task status and every copied file hash; archive it with the
actual wheel hashes. For a published reproduction, use a clean checkout at the exact candidate commit being
reviewed. Build the native wheel from that same candidate tree, without changing it between build and replay.
Do not replace the outer checkout's core, tests or lockfile.

```bash
python3 - "$REPO" "$CORE_SOURCE" "$CORE_BUILD/candidate-snapshot.json" <<'PY'
import hashlib
import json
import subprocess
import sys
from pathlib import Path

source, replay, snapshot = map(Path, sys.argv[1:])
prefix = "rust/topic-chunk-rs"
target = replay / prefix
target.mkdir(parents=True)  # requires a fresh layout; never merge stale candidate files
inventory = subprocess.check_output(
    ["git", "-C", str(source), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", prefix]
).decode("utf-8").split("\0")
hashes = {}
for relative in sorted(set(inventory) - {""}):
    original = source / relative
    if original.is_symlink():
        raise SystemExit(f"Candidate symlink is not supported: {relative}")
    if not original.is_file():
        continue
    data = original.read_bytes()
    destination = replay / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    hashes[relative] = hashlib.sha256(data).hexdigest()
manifest = json.loads((target / "corpus/manifest.json").read_text(encoding="utf-8"))
for relative, expected in manifest["reference"].items():
    if hashlib.sha256((replay / relative).read_bytes()).hexdigest() != expected:
        raise SystemExit(f"Replay source mismatch: {relative}")
if hashlib.sha256((target / "corpus/golden.jsonl").read_bytes()).hexdigest() != manifest["golden_sha256"]:
    raise SystemExit("Replay golden mismatch")
snapshot.write_text(json.dumps({
    "candidate_head": subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(),
    "candidate_status": subprocess.check_output(
        ["git", "-C", str(source), "status", "--porcelain=v1", "--untracked-files=all", "--", prefix], text=True
    ),
    "reference_commit": "1840db817ac6e3f39ce7645c89733648e8892419",
    "candidate_files": hashes,
}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("Frozen reference, current candidate and unchanged golden verified")
PY
# All subsequent README and TOOL-ACCEPTANCE commands use these paths.
REPO="$CORE_SOURCE"
TASK="$REPO/rust/topic-chunk-rs"
```

The reference files remain byte-for-byte frozen even after master updates its lockfile or tests. Candidate
files come from the current review, not an older experiment. All existing reference, installed-candidate and
golden checks remain active. Do not run `record` to repair a failed replay. This reproduces the frozen experiment;
it does not replace validation against the current merged production sources.

## Install the same core in both environments

Set `REFERENCE` and `NATIVE` to absolute paths for two fresh venvs. Use the fixed CPython 3.14.5 build, export
dependencies from the frozen source, and synchronize both environments before installing the local wheels:

```bash
uv venv --python 3.14.5 "$REFERENCE"
uv venv --python 3.14.5 "$NATIVE"
uv export --project "$CORE_SOURCE" --locked --format requirements-txt \
  --no-emit-project --no-emit-local --output-file "$CORE_BUILD/requirements.txt"
uv pip sync --python "$REFERENCE/bin/python" "$CORE_BUILD/requirements.txt"
uv pip sync --python "$NATIVE/bin/python" "$CORE_BUILD/requirements.txt"
uv pip install --python "$REFERENCE/bin/python" --no-deps "$CORE_WHEEL"
uv pip install --python "$NATIVE/bin/python" --no-deps "$CORE_WHEEL" "$NATIVE_WHEEL"
uv pip check --python "$REFERENCE/bin/python"
uv pip check --python "$NATIVE/bin/python"
```

`NATIVE_WHEEL` is the exact experiment wheel built from the PR checkout using README's locked maturin
command. The reference environment must not contain that distribution. Run from outside the checkout using
absolute interpreter paths and no `PYTHONPATH`; do not install editable copies or resolve the core from PyPI.

Then run the README diff/gate commands and TOOL-ACCEPTANCE.md workflow with the replay `REPO` and `TASK`
set above. Focused and SQLite/API acceptance must also collect tests from this replay `REPO`. They still check the exact
Python executable, Python/Unicode/Pydantic versions, installed module bytes, local reference fingerprints and
golden hash. A different interpreter build or changed reference/lock must fail rather than rerecord the golden.
