#!/usr/bin/env bash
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

set -euo pipefail

VERSION=latest
UV_VERSION=0.12.23
PROFILE=local
REGION=${POWERCONTEXT_INSTALL_REGION:-auto}
PYTHON_BIN=""
PYTHON_BIN_DIR=""
INDEX_URL=""
HOSTS=()
NO_HOSTS=false
ENV_FILE=""
GATEWAY=false
GATEWAY_TARGET=""
TEMP_DIR=""
UV_BIN=""
# The caller's PATH decides which pc a new terminal runs; the installer prepends its own directories.
ORIGINAL_PATH=${PATH:-}
REPLACE_PC=false
PC_OCCUPIED=false
GUIDE=https://powercontext.oceanbase.io/en/docs/get-started/quickstart/
GATEWAY_GUIDE=https://powercontext.oceanbase.io/en/docs/operate/install-gateway/

fail() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [[ -n "$TEMP_DIR" ]]; then
        rm -rf -- "$TEMP_DIR"
    fi
}

usage() {
    cat <<'EOF'
Install PowerContext on macOS or Linux. Python and uv need not be installed.

Usage: bash install.sh [--version VERSION] [--index-url URL] [--host HOST]... [--no-hosts] [--gateway] [--replace-pc]

  --version VERSION  Exact package version, or latest (default: latest stable).
                     Integrations use the matching powercontext-vVERSION tag.
  --profile PROFILE local (CLI and Server, default) or client (CLI and Client).
  --region REGION   auto, cn, or global (default: POWERCONTEXT_INSTALL_REGION or auto).
  --index-url URL    HTTPS default package index for this installation.
                     Existing additional uv indexes still take precedence.
  --host HOST        Install this Agent integration; repeat for multiple hosts.
  --no-hosts         Compatibility option; integration setup is skipped by default.
  --env-file PATH   Existing configuration file for selected Agent integrations.
  --gateway          Also install the matching standalone Gateway (pc-gateway)
                     beside the CLI. Requires --profile local, Linux glibc 2.28+
                     or macOS 15+.
  --replace-pc       Replace a pc executable from another program in the uv
                     executable directory (default: stop without installing).
  -h, --help         Show this help.

Agent integration setup runs only for explicitly selected --host values.
Configure and register a personal service separately after installation.

Region priority: --region, POWERCONTEXT_INSTALL_REGION, named timezone, locale
territory, then global. No network location service is queried.
CN defaults: Tsinghua for PyPI, USTC for uv, NJU for Python. Global defaults use
PyPI and Astral's download channels. Unavailable automatic mirrors fall back to
official sources; explicit download settings are preserved without fallback.

Download configuration (independent of the package index):
  POWERCONTEXT_UV_INSTALLER_URL  HTTPS uv installer script URL.
  UV_DOWNLOAD_URL              uv release artifact directory.
  UV_INSTALLER_GITHUB_BASE_URL  GitHub mirror base URL for uv binaries.
  UV_PYTHON_INSTALL_MIRROR      Mirror of python-build-standalone downloads.
  UV_ASTRAL_MIRROR_URL          Astral mirror for uv versions supporting it.
These settings are passed to the official installer and uv without modification.
  POWERCONTEXT_GATEWAY_DOWNLOAD_URL  HTTPS directory with the Gateway release
                               archives (default: the matching GitHub Release).
Existing uv and compatible Python installations are reused.
EOF
}

parse_args() {
    while (($#)); do
        case "$1" in
            --version|--profile|--region|--index-url|--host|--env-file)
                (($# >= 2)) && [[ -n "$2" && "$2" != --* ]] || fail "$1 requires a value"
                case "$1" in
                    --version) VERSION=$2 ;;
                    --profile) PROFILE=$2 ;;
                    --region) REGION=$2 ;;
                    --index-url) INDEX_URL=$2 ;;
                    --host) HOSTS+=("$2") ;;
                    --env-file) ENV_FILE=$2 ;;
                esac
                shift 2
                ;;
            --no-hosts) NO_HOSTS=true; shift ;;
            --gateway) GATEWAY=true; shift ;;
            --replace-pc) REPLACE_PC=true; shift ;;
            -h|--help) usage; exit 0 ;;
            *) fail "Unknown option. Run bash install.sh --help." ;;
        esac
    done
    case "$REGION" in auto|cn|global) ;; *) fail "Use --region auto, cn, or global." ;; esac
    case "$PROFILE" in local|client) ;; *) fail "Use --profile local or client." ;; esac
    [[ "$VERSION" == latest || "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$ ]] || fail "Use latest or an exact package version."
    [[ "$VERSION" != 0.0.* ]] || fail "This installer supports releases starting at 0.1.0."
    if [[ -n "$INDEX_URL" ]]; then
        [[ "$INDEX_URL" == https://?* && "$INDEX_URL" != *[@\?#[:space:]]* ]] ||
            fail "Use an HTTPS index URL without credentials, query parameters, or fragments."
    fi
    if [[ -n "${POWERCONTEXT_UV_INSTALLER_URL:-}" ]]; then
        [[ "$POWERCONTEXT_UV_INSTALLER_URL" == https://?* && "$POWERCONTEXT_UV_INSTALLER_URL" != *[@\?#[:space:]]* ]] ||
            fail "POWERCONTEXT_UV_INSTALLER_URL must be an HTTPS URL without credentials, query parameters, or fragments."
    fi
    if [[ -n "${POWERCONTEXT_GATEWAY_DOWNLOAD_URL:-}" ]]; then
        [[ "$POWERCONTEXT_GATEWAY_DOWNLOAD_URL" == https://?* && "$POWERCONTEXT_GATEWAY_DOWNLOAD_URL" != *[@\?#[:space:]]* ]] ||
            fail "POWERCONTEXT_GATEWAY_DOWNLOAD_URL must be an HTTPS URL without credentials, query parameters, or fragments."
    fi
    # Prefix extraction and the private Core socket require the Gateway on the Server host.
    [[ "$GATEWAY" != true || "$PROFILE" == local ]] || fail "--gateway requires --profile local; run the Gateway on the Server host."
    if [[ "$NO_HOSTS" == true && ${#HOSTS[@]} -gt 0 ]]; then
        fail "--host and --no-hosts cannot be combined."
    fi
    if [[ -n "$ENV_FILE" ]]; then
        [[ -f "$ENV_FILE" ]] || fail "--env-file must name an existing file."
    fi
}

download() {
    local timeout=${3:-30} retries=${4:-3} connect_timeout=${POWERCONTEXT_INSTALL_CONNECT_TIMEOUT:-15}
    [[ "$connect_timeout" =~ ^[1-9][0-9]*$ ]] || fail "POWERCONTEXT_INSTALL_CONNECT_TIMEOUT must be a positive integer."
    if command -v curl >/dev/null 2>&1; then
        # Retry transient fetch failures on the selected source before executing the download.
        curl --proto '=https' --proto-redir '=https' --fail --location --silent --show-error \
            --connect-timeout "$connect_timeout" --max-time "$timeout" --retry "$retries" --retry-connrefused --retry-max-time 120 "$1" -o "$2"
    else
        timeout=${3:-15}
        # wget cannot restrict redirect protocols; reject redirects rather than allow a downgrade.
        # Wget2 may exit successfully on a rejected redirect without creating the output.
        wget --quiet --max-redirect=0 --timeout="$timeout" --tries=1 "$1" -O "$2" && [[ -f "$2" ]] || {
            printf '%s\n' 'wget download failed. Install curl if the HTTPS source requires redirects.' >&2
            return 1
        }
    fi
}

detect_region() {
    local timezone=${TZ:-} locale_name source=explicit
    if [[ "$REGION" == auto ]]; then
        source=timezone
        if [[ -z "$timezone" ]]; then
            timezone=$(readlink /etc/localtime 2>/dev/null || true)
            if [[ "$timezone" != */zoneinfo/* && -f /etc/timezone ]]; then
                IFS= read -r timezone </etc/timezone || true
            fi
        fi
        timezone=${timezone#:}
        timezone=${timezone##*/zoneinfo/}
        case "$timezone" in
            Asia/Shanghai|Asia/Chongqing|Asia/Chungking|Asia/Harbin|Asia/Urumqi|PRC) REGION=cn ;;
            Africa/*|America/*|Antarctica/*|Arctic/*|Asia/*|Atlantic/*|Australia/*|Europe/*|Indian/*|Pacific/*) REGION=global ;;
            *)
                source=locale
                locale_name=${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}
                if [[ -z "$locale_name" || "$locale_name" == C || "$locale_name" == C.* || "$locale_name" == POSIX ]]; then
                    if [[ "$(uname -s)" == Darwin ]]; then
                        locale_name=$(defaults read -g AppleLocale 2>/dev/null || true)
                    fi
                fi
                case "$locale_name" in
                    *_CN|*_CN.*|*_CN@*|*-CN|*-CN.*|*-CN@*) REGION=cn ;;
                    *) REGION=global ;;
                esac
                ;;
        esac
    fi
    printf 'Download region: %s (%s).\n' "$REGION" "$source"
}

has_uv_config_file() {
    [[ -n "${UV_CONFIG_FILE:-}" ]] && return 0
    case "${UV_NO_CONFIG:-}" in 1|true) return 1 ;; esac
    [[ -f "${XDG_CONFIG_HOME:-$HOME/.config}/uv/uv.toml" || -f /etc/uv/uv.toml ]] && return 0
    local directory
    local config_dirs=()
    IFS=: read -r -a config_dirs <<< "${XDG_CONFIG_DIRS:-/etc/xdg}"
    for directory in "${config_dirs[@]}"; do
        [[ -f "$directory/uv/uv.toml" ]] && return 0
    done
    return 1
}

has_uv_configuration() {
    # Let uv resolve its configuration and authentication; do not parse TOML in shell.
    [[ -n "${UV_DEFAULT_INDEX:-}${UV_INDEX:-}${UV_INDEX_URL:-}${UV_EXTRA_INDEX_URL:-}${UV_OFFLINE:-}${UV_NO_INDEX:-}${UV_FIND_LINKS:-}" ]] && return 0
    has_uv_config_file
}

url_available() {
    if command -v curl >/dev/null 2>&1; then
        curl --proto '=https' --proto-redir '=https' --fail --location --silent --head --connect-timeout 5 --max-time 10 "$1" >/dev/null
    else
        wget --quiet --max-redirect=0 --spider --timeout=10 --tries=1 "$1"
    fi
}

index_available() {
    # Probe transport availability only; uv interprets the Simple API and versions.
    if ! download "${1%/}/powercontext/" "$TEMP_DIR/index.html"; then
        printf 'Package mirror is unreachable: %s\n' "$1" >&2
        return 1
    fi
}

check_index() {
    if [[ -z "$INDEX_URL" ]] && has_uv_configuration; then
        printf '%s\n' 'Using existing uv configuration; uv will check the configured indexes.'
        return
    fi
    if [[ -n "${PIP_INDEX_URL:-}${PIP_EXTRA_INDEX_URL:-}" ]]; then
        printf '%s\n' 'uv does not read PIP_INDEX_URL or PIP_EXTRA_INDEX_URL. Use --index-url or uv configuration.'
    fi
    if [[ -n "$INDEX_URL" ]]; then
        # uv owns index authentication and package resolution, including private indexes.
        printf 'Package index: %s\n' "$INDEX_URL"
        return
    fi

    INDEX_URL=https://pypi.org/simple
    if [[ "$REGION" == cn ]]; then
        local mirror=https://pypi.tuna.tsinghua.edu.cn/simple
        printf 'Checking package mirror availability: %s\n' "$mirror"
        if index_available "$mirror"; then
            INDEX_URL=$mirror
        else
            printf '%s\n' 'Automatic package mirror unavailable; using PyPI.'
        fi
    fi
    # A reachable mirror may be stale or incompatible. Let uv report that failure
    # without retrying a tool installation or changing the requested requirement.
    printf 'Package index: %s\n' "$INDEX_URL"
}

download_uv_installer() {
    local started=$SECONDS status=0
    download "$1" "$TEMP_DIR/uv-install.sh" || status=$?
    # curl's transient retries miss disconnects during the TLS handshake (exit 35).
    # Allow one more transfer within the retry window, without a new retry cycle.
    if (( status == 35 && SECONDS - started < 120 )); then
        download "$1" "$TEMP_DIR/uv-install.sh" 30 0
    else
        return "$status"
    fi
}

ensure_uv() {
    local uv_install_dir=${UV_INSTALL_DIR:-$HOME/.local/bin}
    if command -v uv >/dev/null 2>&1; then
        UV_BIN=$(command -v uv)
    elif [[ -x "$uv_install_dir/uv" ]]; then
        UV_BIN="$uv_install_dir/uv"
    else
        case "${UV_OFFLINE:-}" in 1|true) fail "uv is not installed and offline mode disables downloads." ;; esac
        printf 'Installing uv %s in the user executable directory.\n' "$UV_VERSION"
        local installer_url=${POWERCONTEXT_UV_INSTALLER_URL:-https://astral.sh/uv/$UV_VERSION/install.sh}
        local mirror=https://mirrors.ustc.edu.cn/github-release/astral-sh/uv/$UV_VERSION
        local official=https://releases.astral.sh/github/uv/releases/download/$UV_VERSION
        # A custom installer may install another version; never pair it with our pinned mirror.
        if [[ "$REGION" == cn && -z "${POWERCONTEXT_UV_INSTALLER_URL:-}${UV_DOWNLOAD_URL:-}${INSTALLER_DOWNLOAD_URL:-}${UV_INSTALLER_GITHUB_BASE_URL:-}${UV_INSTALLER_GHE_BASE_URL:-}${UV_ASTRAL_MIRROR_URL:-}" ]]; then
            printf 'uv mirror: %s\n' "$mirror"
            if download_uv_installer "$mirror/uv-installer.sh"; then
                # The official shell installer supports an ordered list of artifact sources.
                UV_DOWNLOAD_URL="$mirror $official https://github.com/astral-sh/uv/releases/download/$UV_VERSION" \
                    UV_INSTALL_DIR="$uv_install_dir" UV_NO_MODIFY_PATH=1 sh "$TEMP_DIR/uv-install.sh" || fail "uv installation failed."
            else
                printf '%s\n' 'uv mirror unavailable; using the official installer.'
                download_uv_installer "$installer_url" || fail "Could not download the uv installer."
                UV_INSTALL_DIR="$uv_install_dir" UV_NO_MODIFY_PATH=1 sh "$TEMP_DIR/uv-install.sh" || fail "uv installation failed."
            fi
        else
            download_uv_installer "$installer_url" || fail "Could not download the uv installer. Check POWERCONTEXT_UV_INSTALLER_URL."
            UV_INSTALL_DIR="$uv_install_dir" UV_NO_MODIFY_PATH=1 sh "$TEMP_DIR/uv-install.sh" || fail "uv installation failed. Check the configured download source."
        fi
        UV_BIN="$uv_install_dir/uv"
    fi
    [[ -x "$UV_BIN" ]] || fail "uv executable was not found after installation."
    printf 'Using uv: %s\n' "$UV_BIN"
    PATH="$(dirname "$UV_BIN"):$PATH"
    export PATH
}

ensure_python() {
    if PYTHON_BIN=$("$UV_BIN" python find --system --no-project --no-python-downloads '>=3.11,<4' 2>/dev/null); then
        printf 'Using local Python: %s\n' "$PYTHON_BIN"
        return
    fi
    case "${UV_PYTHON_DOWNLOADS:-}" in never|false|0) fail "No compatible local Python; UV_PYTHON_DOWNLOADS disables downloads." ;; esac
    case "${UV_OFFLINE:-}" in 1|true) fail "No compatible local Python in offline mode." ;; esac
    local mirror=https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone
    local key url suffix automatic_mirror=false
    local python_args=(python install 3.12)
    if [[ "$REGION" == cn && -z "${UV_PYTHON_INSTALL_MIRROR:-}${UV_ASTRAL_MIRROR_URL:-}${UV_PYTHON_DOWNLOADS_JSON_URL:-}" ]] && ! has_uv_config_file; then
        # Ask uv for the exact build URL; platform and archive selection stay with uv.
        "$UV_BIN" python list 'cpython@3.12' --only-downloads --show-urls --color never >"$TEMP_DIR/python-downloads.txt" || fail "Could not resolve a Python download."
        read -r key url <"$TEMP_DIR/python-downloads.txt" || true
        case "$url" in
            https://*/python-build-standalone/releases/download/*)
                suffix=${url#*/python-build-standalone/releases/download/}
                if url_available "$mirror/$suffix"; then
                    printf 'Python mirror: %s\n' "$mirror"
                    python_args+=(--mirror "$mirror")
                    automatic_mirror=true
                else
                    printf '%s\n' 'Python mirror does not provide the requested build; using uv default sources.'
                fi
                ;;
        esac
    fi
    printf '%s\n' 'No compatible local Python found. Installing Python 3.12.'
    if ! "$UV_BIN" "${python_args[@]}"; then
        if [[ "$automatic_mirror" == true ]]; then
            printf '%s\n' 'Python mirror installation failed; retrying with uv default sources.'
            "$UV_BIN" python install 3.12 || fail "Python installation failed. Check UV_PYTHON_INSTALL_MIRROR."
        else
            fail "Python installation failed. Check uv output and UV_PYTHON_INSTALL_MIRROR."
        fi
    fi
    PYTHON_BIN=$("$UV_BIN" python find --system --no-project --no-python-downloads 3.12) || fail "Installed Python was not found."
}

ensure_python3() {
    if { ! command -v python3 >/dev/null 2>&1 ||
        ! "$UV_BIN" python find --no-project --no-python-downloads "$(command -v python3)" >/dev/null 2>&1; } &&
        "$UV_BIN" python find --managed-python --no-project --no-python-downloads 3.12 >/dev/null 2>&1; then
        # uv normally exposes only python3.12; Claude Code hooks need python3.
        "$UV_BIN" python install --default 3.12 || fail "Could not expose the installed Python as python3."
        PYTHON_BIN_DIR=$("$UV_BIN" python dir --bin) || fail "Could not locate Python executables."
        export PATH="$PYTHON_BIN_DIR:$PATH"
    fi
}

select_gateway_target() {
    local arch release major minor
    case "$(uname -m)" in
        x86_64|amd64) arch=x86_64 ;;
        aarch64|arm64) arch=aarch64 ;;
        *) fail "The Gateway has no build for this processor architecture." ;;
    esac
    if [[ "$(uname -s)" == Darwin ]]; then
        release=$(sw_vers -productVersion 2>/dev/null) || release=""
        major=${release%%.*}
        [[ "$major" =~ ^[0-9]+$ ]] || fail "Could not read the macOS version required by the Gateway."
        ((major >= 15)) || fail "The Gateway requires macOS 15 or later (found $release)."
        GATEWAY_TARGET=$arch-apple-darwin
    else
        # Only glibc builds are published; musl systems such as Alpine report no GNU libc version.
        release=$(getconf GNU_LIBC_VERSION 2>/dev/null) || release=""
        [[ "$release" =~ ^glibc\ ([0-9]+)\.([0-9]+) ]] ||
            fail "The Gateway requires glibc 2.28 or later; musl systems such as Alpine are not supported."
        major=${BASH_REMATCH[1]}
        minor=${BASH_REMATCH[2]}
        ((major > 2 || (major == 2 && minor >= 28))) || fail "The Gateway requires glibc 2.28 or later (found ${release#glibc })."
        GATEWAY_TARGET=$arch-unknown-linux-gnu
    fi
    command -v tar >/dev/null 2>&1 || fail "Gateway installation requires tar."
    command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 ||
        fail "Gateway installation requires sha256sum or shasum."
}

install_gateway() {
    local tool_bin=$1
    local archive="powercontext-gateway-$VERSION-$GATEWAY_TARGET.tar.gz"
    local base=${POWERCONTEXT_GATEWAY_DOWNLOAD_URL:-https://github.com/oceanbase/powercontext/releases/download/powercontext-v$VERSION}
    local directory="$TEMP_DIR/gateway"
    local expected name actual reported
    base=${base%/}
    mkdir "$directory"
    printf 'Installing Gateway %s for %s from %s.\n' "$VERSION" "$GATEWAY_TARGET" "$base"
    if ! download "$base/$archive" "$directory/$archive" 600 || ! download "$base/$archive.sha256" "$directory/$archive.sha256"; then
        printf '%s\n' 'Could not download the Gateway archive. A release without Gateway archives must be built from source.' >&2
        return 1
    fi
    read -r expected name <"$directory/$archive.sha256" || true
    if command -v sha256sum >/dev/null 2>&1; then
        actual=$(sha256sum "$directory/$archive")
    else
        actual=$(shasum -a 256 "$directory/$archive")
    fi
    if [[ "$name" != "$archive" || ! "$expected" =~ ^[0-9a-f]{64}$ || "${actual%% *}" != "$expected" ]]; then
        printf '%s\n' 'Gateway archive checksum verification failed.' >&2
        return 1
    fi
    # Release archives hold regular files at their root; take only the executable.
    if ! tar -xzf "$directory/$archive" -C "$directory" pc-gateway || [[ ! -f "$directory/pc-gateway" || -L "$directory/pc-gateway" ]]; then
        printf '%s\n' 'Gateway archive does not contain the pc-gateway executable.' >&2
        return 1
    fi
    chmod 755 "$directory/pc-gateway"
    if ! reported=$("$directory/pc-gateway" --version); then
        printf '%s\n' 'Downloaded Gateway does not run on this system.' >&2
        return 1
    fi
    if [[ "$reported" != "pc-gateway $VERSION ("*"; $GATEWAY_TARGET)" ]]; then
        printf 'Downloaded Gateway reports a different release: %s\n' "$reported" >&2
        return 1
    fi
    # Copy beside the target, then rename, so PATH never exposes a partial executable.
    mkdir -p "$tool_bin"
    if ! cp "$directory/pc-gateway" "$tool_bin/.pc-gateway.$$" || ! chmod 755 "$tool_bin/.pc-gateway.$$" ||
        ! mv -f "$tool_bin/.pc-gateway.$$" "$tool_bin/pc-gateway"; then
        rm -f -- "$tool_bin/.pc-gateway.$$"
        printf 'Could not install pc-gateway in %s.\n' "$tool_bin" >&2
        return 1
    fi
    printf 'Gateway installed: %s\n' "$reported"
}

first_pc_on_caller_path() {
    local directory
    local directories=()
    IFS=: read -r -a directories <<< "$ORIGINAL_PATH"
    for directory in "${directories[@]}"; do
        if [[ -f "${directory:-.}/pc" && -x "${directory:-.}/pc" ]]; then
            printf '%s\n' "${directory:-.}/pc"
            return 0
        fi
    done
    return 1
}

pc_belongs_to_powercontext() {
    # uv links tool executables into the tool environment; any other file belongs to another program.
    local own target
    [[ -L "$1" ]] || return 1
    own="$("$UV_BIN" tool dir)/powercontext/bin/pc" || return 1
    [[ "$1" -ef "$own" ]] && return 0
    # A link left behind after the tool environment was removed still names uv's own path.
    target=$(readlink "$1") || return 1
    [[ "$target" == "$own" ]]
}

check_pc_before_install() {
    local tool_bin=$1
    # A pc elsewhere on PATH does not conflict with uv; check_pc_after_install reports shadowing.
    [[ -e "$tool_bin/pc" || -L "$tool_bin/pc" ]] || return 0
    ! pc_belongs_to_powercontext "$tool_bin/pc" || return 0
    PC_OCCUPIED=true
    if [[ "$REPLACE_PC" == true ]]; then
        printf 'Replacing %s from another program, as --replace-pc requested.\n' "$tool_bin/pc"
        return 0
    fi
    # uv either refuses to install or, with --force, overwrites the file; stop before either happens.
    fail "$tool_bin/pc already belongs to another program. PowerContext was not installed so that file is not overwritten. Rename or move it and run the installer again, or rerun with --replace-pc to replace it."
}

check_pc_after_install() {
    local tool_bin=$1 reported first
    # Releases without a pc executable, or a pc kept from another program, need no further note.
    pc_belongs_to_powercontext "$tool_bin/pc" || return 0
    if ! reported=$("$tool_bin/pc" --version) || [[ "$reported" != *"powercontext $VERSION)"* ]]; then
        printf 'Note: %s did not report PowerContext %s; use the powercontext command.\n' "$tool_bin/pc" "$VERSION"
        return 0
    fi
    # Without pc on the caller's PATH, the PATH instructions above already apply.
    first=$(first_pc_on_caller_path) || return 0
    if [[ ! "$first" -ef "$tool_bin/pc" ]]; then
        printf 'Note: pc in a new terminal runs %s, another program earlier in PATH, not PowerContext.\n' "$first"
        printf '  Use the powercontext command instead, or put %s before it in PATH.\n' "$tool_bin"
    fi
}

resolve_latest_version() {
    # Restrict only PowerContext to stable releases; its dependencies may require betas.
    printf 'powercontext\n' >"$TEMP_DIR/release.in"
    # Ignore the invoking project's settings while retaining user and explicit uv configuration.
    : >"$TEMP_DIR/uv.toml"
    local resolve_args=(pip compile --project "$TEMP_DIR" --no-deps --upgrade --resolution highest --prerelease disallow
        --python "$PYTHON_BIN" --no-python-downloads --no-header --no-annotate --no-generate-hashes
        --output-file "$TEMP_DIR/release.txt" "$TEMP_DIR/release.in")
    [[ -z "$INDEX_URL" ]] || resolve_args+=(--default-index "$INDEX_URL")
    "$UV_BIN" "${resolve_args[@]}" >/dev/null || fail "Could not select the latest stable PowerContext release. Check uv indexes and Python compatibility."
    local line
    while IFS= read -r line; do
        if [[ "$line" =~ ^powercontext==([0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
            VERSION=${BASH_REMATCH[1]}
        fi
    done <"$TEMP_DIR/release.txt"
    [[ "$VERSION" != latest ]] || fail "uv did not resolve a stable PowerContext release."
}

main() {
    parse_args "$@"
    case "$(uname -s)" in
        Darwin|Linux) ;;
        *) fail "Use the Windows instructions in the installation guide. This script supports macOS and Linux." ;;
    esac
    [[ -n "${HOME:-}" ]] || fail "HOME is not set."
    command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || fail "Install curl or wget first."
    if [[ ${#HOSTS[@]} -gt 0 ]]; then
        command -v git >/dev/null 2>&1 || fail "Agent integration setup requires Git. Install Git or use --no-hosts."
    fi
    # Reject an unsupported Gateway platform before changing the installed runtime.
    [[ "$GATEWAY" != true ]] || select_gateway_target
    TEMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/powercontext-install.XXXXXX")
    trap cleanup EXIT
    detect_region
    ensure_uv
    ensure_python
    ensure_python3
    check_index
    [[ -z "$INDEX_URL" ]] || export UV_DEFAULT_INDEX="$INDEX_URL"

    check_pc_before_install "$("$UV_BIN" tool dir --bin)"

    local requirement='powercontext[cli,server]'
    [[ "$PROFILE" != client ]] || requirement='powercontext[cli]'
    local install_args=(tool install --python "$PYTHON_BIN" --no-python-downloads)
    # Exact versions install without --force, and uv then refuses to replace another program's pc.
    [[ "$PC_OCCUPIED" != true || "$VERSION" == latest ]] || install_args+=(--force)
    if [[ "$VERSION" == latest ]]; then
        resolve_latest_version
        # Older uv retains installed prereleases unless it resolves a fresh tool environment.
        install_args+=(--upgrade --force)
    fi
    requirement="$requirement==$VERSION"
    if [[ ${#HOSTS[@]} -gt 0 && "$PROFILE" == client ]]; then
        # Verify the selected client package supports setup before replacing the installed tool.
        local probe_args=(tool run --isolated --python "$PYTHON_BIN" --no-python-downloads --from "$requirement")
        [[ -z "$INDEX_URL" ]] || probe_args+=(--default-index "$INDEX_URL")
        POWERCONTEXT_NO_DEPRECATION_NOTICE=1 "$UV_BIN" "${probe_args[@]}" powercontext setup --help >/dev/null ||
            fail "Client integration setup preflight failed. Check uv output, use --profile local, or omit --host."
    fi
    install_args+=("$requirement")
    [[ -z "$INDEX_URL" ]] || install_args+=(--default-index "$INDEX_URL")
    printf 'Installing PowerContext %s.\n' "$VERSION"
    "$UV_BIN" "${install_args[@]}" ||
        fail "Installation failed. Check the uv error: Python downloads use UV_PYTHON_INSTALL_MIRROR or UV_ASTRAL_MIRROR_URL; Python packages use uv indexes."

    local tool_bin
    tool_bin=$("$UV_BIN" tool dir --bin)
    export PATH="$tool_bin:$PATH"
    local installed_version
    installed_version=$("$tool_bin/powercontext" --version) || fail "Package installed, but CLI version verification failed. Check uv output and retry installation."
    [[ "$installed_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$ ]] || fail "Package installed, but CLI release version verification failed. Check uv output and retry installation."
    [[ "$VERSION" == latest || "$VERSION" == "$installed_version" ]] || fail "Package installed, but the CLI version differs from the requested release. Retry installation with the intended version."
    # Help checks import and command availability without configuring or starting a service.
    "$tool_bin/powercontext" --help >/dev/null ||
        fail "Package installed, but CLI help verification failed. Retry installation after reviewing the command error."
    "$tool_bin/powercontext" capabilities --help >/dev/null ||
        fail "Package installed, but Client command verification failed (capabilities --help). Retry installation after reviewing the command error."
    if [[ "$PROFILE" == local ]]; then
        "$tool_bin/powercontext" config init --help >/dev/null ||
            fail "Package installed, but configuration command verification failed (config init --help). Retry installation after reviewing the command error."
        "$tool_bin/powercontext" server run --help >/dev/null ||
            fail "Package installed, but Server command verification failed (server run --help). Retry installation after reviewing the command error."
    fi
    VERSION=$installed_version
    printf 'Runtime installed: %s (%s)\n' "$VERSION" "$PROFILE"
    printf 'For a new terminal, add these directories to PATH if needed:\n'
    if [[ -n "$PYTHON_BIN_DIR" ]]; then
        printf '  export PATH=%q:%q:%q:"%s"\n' "$PYTHON_BIN_DIR" "$(dirname "$UV_BIN")" "$tool_bin" "\$PATH"
    else
        printf '  export PATH=%q:%q:"%s"\n' "$(dirname "$UV_BIN")" "$tool_bin" "\$PATH"
    fi
    check_pc_after_install "$tool_bin"

    local gateway_status=0
    if [[ "$GATEWAY" == true ]]; then
        install_gateway "$tool_bin" || gateway_status=1
    fi

    local setup_status=0
    if [[ ${#HOSTS[@]} -gt 0 ]]; then
        local setup_args=(setup)
        [[ -z "$ENV_FILE" ]] || setup_args+=(--env-file "$ENV_FILE")
        local agent
        for agent in "${HOSTS[@]}"; do
            POWERCONTEXT_NO_DEPRECATION_NOTICE=1 "$tool_bin/powercontext" "${setup_args[@]}" "$agent" \
                --source oceanbase/powercontext --ref "powercontext-v$VERSION" || setup_status=$?
        done
    fi
    if [[ "$PROFILE" == local ]]; then
        printf '\nConfigure a local Server: powercontext config init --output .env\n'
        printf 'After saving, validate the file and register the personal service:\n'
        printf '  powercontext config validate --env-file .env\n'
        printf '  powercontext service install --env-file .env\n  powercontext service status\n'
        printf '%s\n' 'Load the generated Client settings, then run powercontext ready and powercontext capabilities.'
        printf '%s\n' 'A native user-service manager and loopback Server bind are required. For development or temporary use, run powercontext server run.'
        printf '  %s\n' "$GUIDE"
        if [[ "$GATEWAY" == true && $gateway_status == 0 ]]; then
            printf '\nConfigure and start pc-gateway after the Server:\n  %s\n' "$GATEWAY_GUIDE"
        fi
    else
        printf '\nConnect to your existing Server:\n  %s\n' \
            'https://powercontext.oceanbase.io/en/docs/operate/connect-remote-server/'
    fi
    if ((gateway_status != 0)); then
        fail "Runtime installed, but Gateway installation did not complete. Retry with --gateway or follow $GATEWAY_GUIDE"
    fi
    if ((setup_status != 0)); then
        fail "Runtime installed, but integration setup did not complete. Review its results and retry setup with powercontext-v$VERSION."
    fi
}

main "$@"
