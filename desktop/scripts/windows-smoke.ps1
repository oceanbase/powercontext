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

# CI only: this does not qualify interactive or standard-user behavior.
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'Run on a disposable GitHub Actions runner.' }
$desktopRoot = Split-Path -Parent $PSScriptRoot
$packages = @(Get-ChildItem -LiteralPath "$desktopRoot/src-tauri/target/release/bundle/nsis" -Filter '*-setup.exe')
if ($packages.Count -ne 1) { throw 'Expected exactly one installer.' }
$package = $packages[0]
$testRoot = Join-Path $env:RUNNER_TEMP "desktop-smoke-$([guid]::NewGuid().ToString('N'))"
$installDir = Join-Path $testRoot '中文安装目录'
$installedExecutable = Join-Path $installDir 'powercontext-desktop.exe'
$uninstaller = Join-Path $installDir 'uninstall.exe'
$sentinel = Join-Path $testRoot 'external-data.txt'
New-Item -ItemType Directory -Path $testRoot | Out-Null
Set-Content -LiteralPath $sentinel -Value 'Synthetic external data; not a Server database.' -Encoding utf8
$sentinelHash = (Get-FileHash -LiteralPath $sentinel).Hash
$uninstall = $null
try {
    # NSIS /D must be last and unquoted, including paths with spaces.
    $installer = Start-Process -FilePath $package.FullName -ArgumentList "/S /D=$installDir" -PassThru -Wait -WindowStyle Hidden
    if ($installer.ExitCode -ne 0) { throw "Installer failed with exit code $($installer.ExitCode)." }
    if (-not (Test-Path -LiteralPath $installedExecutable)) {
        throw 'Installed executable missing.'
    }
    uv run --no-sync python "$desktopRoot/tests/installed_ui.py" $installedExecutable
    if ($LASTEXITCODE -ne 0) { throw 'Installed native UI check failed.' }
} finally {
    # Only the exact task-owned installed program may be cleaned up after a failed UI run.
    Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -eq $installedExecutable } | ForEach-Object { Stop-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }
    if (Test-Path -LiteralPath $uninstaller) {
        $uninstall = Start-Process -FilePath $uninstaller -ArgumentList "/S _?=$installDir" -PassThru -Wait -WindowStyle Hidden
        if ($uninstall.ExitCode -ne 0) { throw "Uninstaller failed with exit code $($uninstall.ExitCode)." }
        if (Test-Path -LiteralPath $installedExecutable) {
            throw 'Uninstall did not remove the application.'
        }
    }
    if (-not (Test-Path -LiteralPath $sentinel) -or (Get-FileHash -LiteralPath $sentinel).Hash -ne $sentinelHash) {
        throw 'External sentinel changed.'
    }
}
if ($null -eq $uninstall) { throw 'Installed uninstaller was missing.' }
