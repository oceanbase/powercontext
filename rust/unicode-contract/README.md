# Python and Unicode compatibility probes

This directory contains the isolated research deliverable for [PowerContext #2739](https://github.com/oceanbase/powercontext/issues/2739). It records Python reference behavior and inspects the fixed #2735 candidate without building, loading, selecting, or enabling a native backend.

- Python reference: `ca935e10daa68e5302cc0a5b1392618f49265932`.
- Read-only candidate: `a774fd0b8b2ac1729f5dd9121c34e968dd980905`.
- Contract: `2026-11-22.1`; report: [`REPORT.md`](REPORT.md).
- Snapshot ID: `1751255699029bfc227cdcbc4b4587d33071a9144935d8ab1ddc5f91b01b5083`; manifest: [`evidence/snapshot.json`](evidence/snapshot.json). The manifest covers probe sources, fixtures, repository state, dependencies and the environment; its ID projection covers report/evidence content, and the separate delivery seal covers their final raw bytes and final Git state.
- Product migration, native execution, performance, default integration, and R/F/E: **NOT_RUN / N/A**.

## Safety and fixture format

Only synthetic inputs are used. `fixtures/cases.json` stores strings as arrays of integer codepoints with explicit type tags. `fixture_codec.py` constructs them with `chr()` and joining; it never performs a UTF-16 or UTF-8 round-trip that could merge an explicit surrogate pair. Result containers retain `str`/`str` subclass, `bytes`, `tuple`, `list`, `bool`, and `int` distinctions. UTF-8 strict and `surrogatepass` results are separate observations, not the input encoding.

The matrix sets `UV_PROJECT_ENVIRONMENT` to a temporary directory and uses `uv sync --locked`; it does not install an interpreter, alter the root lockfile, or use the repository `.venv`. The fixed candidate generator and both negative controls run only in temporary directories. Raw bytes, LF-normalized bytes, and semantic JSON are compared separately.

## Reproduce the recorded Windows x64 matrix

Run PowerShell from the repository root. The four paths below are the interpreters used for the recorded evidence; substitute other **already installed** CPython paths when reproducing elsewhere. Do not infer a missing interpreter's result from UCD tables.

```powershell
$Task = Join-Path (Resolve-Path .).Path "rust\unicode-contract"
$Evidence = Join-Path $Task "evidence"
$Fixtures = Join-Path $Task "fixtures\cases.json"
$Temp = Join-Path (Resolve-Path .).Path ".powercontext\pc2739-matrix"
$Py311 = "C:\Users\AORUS\AppData\Roaming\uv\python\cpython-3.11-windows-x86_64-none\python.exe"
$Py312 = "C:\Users\AORUS\AppData\Roaming\uv\python\cpython-3.12-windows-x86_64-none\python.exe"
$Py313 = "C:\Python313\python.exe"
$Py314 = "C:\Users\AORUS\AppData\Roaming\uv\python\cpython-3.14-windows-x86_64-none\python.exe"

C:\Python313\python.exe -B (Join-Path $Task "probes\run_matrix.py") `
  --python "3.11=$Py311" `
  --python "3.12=$Py312" `
  --python "3.13=$Py313" `
  --python "3.14=$Py314" `
  --temp-root $Temp `
  --output (Join-Path $Evidence "matrix.json")
```

Expected recorded outcome for the complete four-interpreter run: `recorded 33 commands; unexpected_nonzero=0; native=NOT_RUN`. A missing interpreter must instead be passed with `--missing 3.14` and remains `BLOCKED_NO_EXISTING_INTERPRETER`; it is not counted as an unexpected failure, but no PASS may be claimed for that row.

The matrix performs, per available interpreter: locked sync, identity, complete installed-package resolution, public-entry recording, same-input replay comparison, fixed-generator comparison, two targeted negative controls, and the two focused existing test files. It writes all command lines, exit codes, stdout/stderr, and durations to `evidence/matrix.json`.

## Individual probe commands

The following commands assume the variables above and the temporary environments created by the matrix. They overwrite only their named research evidence outputs.

### Interpreter identity

```powershell
$EnvPython = Join-Path $Temp "env-313\Scripts\python.exe"
& $EnvPython -B (Join-Path $Task "probes\pyver.py")
```

### Candidate inventory (read-only Git blobs)

```powershell
python -B (Join-Path $Task "probes\candidate_inventory.py") `
  --candidate a774fd0b8b2ac1729f5dd9121c34e968dd980905 `
  --output (Join-Path $Evidence "candidate-inventory.json")
```

### Real public-entry recording and replay

```powershell
& $EnvPython -B (Join-Path $Task "probes\contract_probe.py") `
  --fixtures $Fixtures `
  --output (Join-Path $Evidence "cpython-3.13.json")

& $EnvPython -B (Join-Path $Task "probes\contract_probe.py") `
  --fixtures $Fixtures `
  --output (Join-Path $Evidence "cpython-3.13-replay.json") `
  --check (Join-Path $Evidence "cpython-3.13.json")
```

The replay compares `cases` and `default_projection`, including values, types, exceptions, and offsets. It is a determinism check against a fixed Python recording, not a native comparison or an independent semantic oracle.

### Fixed generator in a disposable directory

```powershell
& $EnvPython -B (Join-Path $Task "probes\generator_probe.py") `
  --candidate a774fd0b8b2ac1729f5dd9121c34e968dd980905 `
  --output (Join-Path $Evidence "generator-3.13.json") `
  --temp-root $Temp
```

A runtime UCD outside 14.0.0, 15.0.0, 15.1.0, and 16.0.0 is explicitly `BLOCKED`; no nearest-version fallback is used.

### Targeted negative controls

```powershell
& $EnvPython -B (Join-Path $Task "probes\negative_controls.py") `
  --fixtures $Fixtures `
  --reference (Join-Path $Evidence "cpython-3.13.json") `
  --output (Join-Path $Evidence "negative-3.13.json") `
  --temp-root $Temp
```

The wrapper first requires the unchanged reference to exit 0 with no mismatch and requires its recorded fixture SHA-256 to match the current fixture. Only then does it run the two mutations. Each mutation must exit nonzero at its exact dynamic `cases[i]...codepoints` or `cases[i].observations.character_properties[j].assigned_by_generator_rule` path; an unrelated `cases[0]` mismatch, import failure, or other error does not satisfy a control. A contaminated baseline leaves both controls `NOT_RUN` and yields `status: FAIL`. The original fixture and reference SHA-256 identities must remain unchanged.

### Existing focused tests

```powershell
& $EnvPython -B -m pytest `
  tests/builtin/artifacts/test_text_search_admission.py `
  tests/builtin/artifacts/topic_memory/test_chunking.py `
  -q -rs

# Probe regressions, including a real poisoned-baseline negative-control run
& $EnvPython -B -m pytest rust/unicode-contract/tests -q
```

`evidence/cpython-*.json` records the actual `powercontext.__file__`, source hashes, Jieba version/dictionary hash/total, analyzer version, and `HMM=False`. `matrix.json` records all 81 installed packages per interpreter and the test/skip counts.

## Probe lint and formatting

Use Ruff from the locked temporary environment:

```powershell
& $EnvPython -B -m ruff check (Join-Path $Task "probes")
& $EnvPython -B -m ruff format --check (Join-Path $Task "probes")
```

## Snapshot manifest and delivery seal

After all probe sources, fixtures, report text, and evidence are final, run these commands from the repository root with the locked Python environment used for the snapshot generator:

```powershell
& $EnvPython -B rust\unicode-contract\probes\snapshot.py generate
& $EnvPython -B rust\unicode-contract\probes\snapshot.py bind
& $EnvPython -B rust\unicode-contract\probes\snapshot.py seal
& $EnvPython -B rust\unicode-contract\probes\snapshot.py verify
```

`generate` records HEAD, raw porcelain-v2 status, cached/worktree binary diff SHA-256 values, every untracked file's type/mode/raw-byte identity, submodules, whitelisted environment values, dependency resolutions, tool versions, relevant source/Jieba/runtime inputs, and the contract identity. It computes `snapshot_id` as SHA-256 over canonical UTF-8 JSON with sorted keys, compact separators, non-ASCII characters preserved, and NaN forbidden.

Because evidence and Markdown then contain that ID, a raw hash of those files inside the ID manifest would be circular. The manifest therefore records their bytes with `PENDING` in the binding fields. `verify` replaces the actual ID bytes with `PENDING` and requires every other report/evidence byte to match that record. The separate `delivery_sha256` seals the final raw report/evidence bytes and final raw Git status/diff state. The snapshot document's own canonical ID and delivery hashes detect edits; its unavoidable self-hash omission is recorded explicitly in `git.untracked_files`.

`verify` is read-only. Run it in the original recorded environment to check external interpreter/Jieba paths as well as repository inputs. A different checkout or missing virtualenv can still recompute the canonical ID from the preserved manifest, but full file identity verification requires those recorded paths or a writable reproduction with the same inputs. Any source, fixture, evidence, report, dependency, or Git-state change requires regenerating and rebinding the snapshot rather than reusing the old ID.

No command in this README builds native code, forces a Rust backend, benchmarks it, changes default routing, or establishes wheel/platform support.
