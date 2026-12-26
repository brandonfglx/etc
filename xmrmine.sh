#!/usr/bin/env bash
set -euo pipefail

# Default Configuration
XMRIG_REPO="brandonfglx/donationless-xmrig"
P2POOL_REPO="SChernykh/p2pool"
MONERO_REPO="monero-project/monero"
MONERO_CLI_BASE="https://downloads.getmonero.org/cli"
MONERO_HASHES_URL="https://www.getmonero.org/downloads/hashes.txt"

INSTALL_DIR="/usr/local/xmrmine"
XMRIG_BIN="${INSTALL_DIR}/xmrig"
MONEROD_BIN="${INSTALL_DIR}/monerod"
P2POOL_BIN="${INSTALL_DIR}/p2pool"

XMRIG_CONFIG="${INSTALL_DIR}/xmrig.json"
MONEROD_CONFIG="${INSTALL_DIR}/monerod.conf"
P2POOL_CONFIG="${INSTALL_DIR}/p2pool.conf"

TMP_DIR=""
READY_TIMEOUT=120
CHILD_PIDS=""
DEAD_PID=""
CHILD_STATUS=0
RELEASE_JSON=""
LATEST_VERSION=""
FOUND_URL=""
EXPECTED_HASH=""

FORCE=false
NO_TUI=false
UPDATE_ALL=false
UPDATE_MONEROD=false
UPDATE_P2POOL=false
UPDATE_XMRIG=false
RUN_XMRIG=false
RUN_MONEROD=false
RUN_P2POOL=false

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Launch the selected component(s). On an interactive terminal they run
under the xmrmine_tui.py console: the selected program's output fills
the screen, typed input at the bottom bar goes to the selected program
only when you press Enter, /switch <program> changes selection,
/new <program> [flags] launches another program, /quit <program>
stops one (refused if it breaks the xmrig > p2pool > monerod shutdown
order unless --force), /close detaches the console while keeping the
programs running (rerun xmrmine to reattach), and /exit stops
everything in xmrig > p2pool > monerod order. Startup is staggered in
dependency order (monerod, then p2pool, then xmrig), waiting for each
to become ready before starting the next. With --no-tui (or a
non-terminal stdin/stdout) the legacy behaviour applies: a single
component is exec'd directly, multiple components are supervised and
Ctrl-C stops everything. At least one component must be selected
(unless --update alone).

Options:
  -m, --monerod          Launch monerod
  -p, --p2pool           Launch p2pool
  -x, --xmrig            Launch xmrig
  -u, --update <component>
                         Download the latest release of the named
                         component: monerod, p2pool, or xmrig
                         (binaries already at the latest version are
                         skipped). May be repeated. With no component,
                         updates all components. With no launch flags,
                         updates and exits without launching.
  -f, --force            Bypass SHA256 checksum verification failures
      --no-tui             Legacy mode even on a terminal (no console;
                           see above). Automatic off-terminal.
      --xmrig-config <path>    xmrig config (default: ${XMRIG_CONFIG})
      --monerod-config <path>  monerod config (default: ${MONEROD_CONFIG})
      --p2pool-config <path>   p2pool config (default: ${P2POOL_CONFIG})
  -h, --help             Display this help message
EOF
    exit "${1:-1}"
}

set_update_target() {
    case "$1" in
        all)         UPDATE_ALL=true ;;
        monerod|m)   UPDATE_MONEROD=true ;;
        p2pool|p)    UPDATE_P2POOL=true ;;
        xmrig|x)     UPDATE_XMRIG=true ;;
        *)
            echo "Error: Invalid --update component: $1 (expected monerod, p2pool, or xmrig)" >&2
            usage 1 >&2 ;;
    esac
}

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
    case "$1" in
        --) shift; break ;;
        --update)
            if [[ $# -ge 2 && "$2" != -* ]]; then
                set_update_target "$2"; shift
            else
                UPDATE_ALL=true
            fi ;;
        --update=*)
            if [[ -z "${1#--update=}" ]]; then
                UPDATE_ALL=true
            else
                set_update_target "${1#--update=}"
            fi ;;
        --force)    FORCE=true ;;
        --no-tui)   NO_TUI=true ;;
        --xmrig)    RUN_XMRIG=true ;;
        --monerod)  RUN_MONEROD=true ;;
        --p2pool)   RUN_P2POOL=true ;;
        --help)     usage 0 ;;
        --xmrig-config)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --xmrig-config requires a non-empty path." >&2
                usage 1 >&2
            fi
            XMRIG_CONFIG="$2"; shift ;;
        --xmrig-config=*)
            if [[ -z "${1#--xmrig-config=}" ]]; then
                echo "Error: --xmrig-config requires a non-empty path." >&2
                usage 1 >&2
            fi
            XMRIG_CONFIG="${1#--xmrig-config=}" ;;
        --monerod-config)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --monerod-config requires a non-empty path." >&2
                usage 1 >&2
            fi
            MONEROD_CONFIG="$2"; shift ;;
        --monerod-config=*)
            if [[ -z "${1#--monerod-config=}" ]]; then
                echo "Error: --monerod-config requires a non-empty path." >&2
                usage 1 >&2
            fi
            MONEROD_CONFIG="${1#--monerod-config=}" ;;
        --p2pool-config)
            if [[ $# -lt 2 || -z "$2" ]]; then
                echo "Error: --p2pool-config requires a non-empty path." >&2
                usage 1 >&2
            fi
            P2POOL_CONFIG="$2"; shift ;;
        --p2pool-config=*)
            if [[ -z "${1#--p2pool-config=}" ]]; then
                echo "Error: --p2pool-config requires a non-empty path." >&2
                usage 1 >&2
            fi
            P2POOL_CONFIG="${1#--p2pool-config=}" ;;
        --*)
            echo "Error: Unknown option: $1" >&2
            usage 1 >&2 ;;
        -?*)
            cluster="${1#-}"
            for ((i = 0; i < ${#cluster}; i++)); do
                opt="${cluster:i:1}"
                case "$opt" in
                    u)
                        rest="${cluster:i+1}"
                        if [[ "$rest" == "monerod" || "$rest" == "p2pool" || "$rest" == "xmrig" || "$rest" == "all" ]]; then
                            set_update_target "$rest"
                            break
                        elif [[ $# -ge 2 && "$2" != -* ]]; then
                            set_update_target "$2"
                            shift
                        else
                            UPDATE_ALL=true
                        fi ;;
                    f) FORCE=true ;;
                    x) RUN_XMRIG=true ;;
                    m) RUN_MONEROD=true ;;
                    p) RUN_P2POOL=true ;;
                    h) usage 0 ;;
                    *) echo "Error: Unknown option: -$opt" >&2; usage 1 >&2 ;;
                esac
            done ;;
        *) echo "Error: Unexpected argument: $1" >&2; usage 1 >&2 ;;
    esac
    shift
done

if [[ $# -gt 0 ]]; then
    echo "Error: Unexpected argument: $1" >&2
    usage 1 >&2
fi

# ---------------------------------------------------------------------------
# Platform detection
# ---------------------------------------------------------------------------
detect_platform() {
    local os arch
    os="$(uname -s | tr '[:upper:]' '[:lower:]')"
    arch="$(uname -m)"

    case "$os" in
        linux*)  OS_PATTERN="linux" ;;
        darwin*) OS_PATTERN="macos" ;;
        *)       echo "Error: Unsupported OS ($os)" >&2; exit 1 ;;
    esac

    case "$arch" in
        x86_64|amd64)  XMRIG_ARCH_PATTERN="x64";  P2POOL_ARCH_PATTERN="x64" ;;
        arm64|aarch64) XMRIG_ARCH_PATTERN="arm64"; P2POOL_ARCH_PATTERN="aarch64" ;;
        *)             echo "Error: Unsupported architecture ($arch)" >&2; exit 1 ;;
    esac

    if [[ "$OS_PATTERN" == "macos" && "$XMRIG_ARCH_PATTERN" == "arm64" ]]; then
        MONERO_PLATFORM="mac-armv8"
    elif [[ "$OS_PATTERN" == "macos" ]]; then
        MONERO_PLATFORM="mac-x64"
    elif [[ "$XMRIG_ARCH_PATTERN" == "arm64" ]]; then
        MONERO_PLATFORM="linux-armv8"
    else
        MONERO_PLATFORM="linux-x64"
    fi
}

# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------
fetch_latest_release() {
    local repo="$1"
    RELEASE_JSON=$(curl -fsSL \
        -H "Accept: application/vnd.github+json" \
        -H "User-Agent: xmrmine-installer" \
        "https://api.github.com/repos/${repo}/releases/latest") || {
        echo "Error: Failed to fetch latest release metadata from ${repo}" >&2
        exit 1
    }
}

# Sets LATEST_VERSION (without leading v) from RELEASE_JSON.
json_latest_version() {
    LATEST_VERSION=$(echo "$RELEASE_JSON" \
        | grep -oE '"tag_name":[[:space:]]*"[^"]+"' \
        | head -n 1 \
        | sed -E 's/.*"([^"]+)"$/\1/; s/^v//') || true
    if [[ -z "$LATEST_VERSION" ]]; then
        echo "Error: Could not determine the latest release version." >&2
        exit 1
    fi
}

# Sets FOUND_URL to the first release asset URL matching the given regex.
find_release_url() {
    local pattern="$1"
    FOUND_URL=$(echo "$RELEASE_JSON" | grep -oE "https://[^\"]+${pattern}" | head -n 1) || true
}

# Monero versions have four components (0.18.5.5); xmrig/p2pool have three.
installed_version() {
    local bin="$1" version=""
    version=$("$bin" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?' | head -n 1) || true
    echo "$version"
}

hash_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

# Sets EXPECTED_HASH from a downloaded checksums file.
# Format "standard": "<hash>  <filename>" lines (xmrig SHA256SUMS, Monero hashes.txt).
# Format "p2pool":   "Name: <filename>" / "SHA256: <hash>" blocks (sha256sums.txt.asc).
extract_expected_hash() {
    local asset_name="$1" format="$2" sums_file="$3"
    EXPECTED_HASH=""
    if [[ "$format" == "p2pool" ]]; then
        EXPECTED_HASH=$(awk -v n="$asset_name" \
            '$0 == "Name: " n {found=1; next} found && /^SHA256:/ {print $2; exit}' \
            "$sums_file") || true
    else
        EXPECTED_HASH=$(grep -F -- "$asset_name" "$sums_file" | awk '{print $1}' | head -n 1) || true
    fi
}

# Download an archive, verify its checksum, extract and install the named
# binary to the destination path. Exits the script on fatal errors.
download_and_install() {
    local url="$1" sums_url="$2" sums_format="$3" bin_name="$4" dest="$5" label="$6"
    local asset_name computed_hash extracted_bin

    asset_name=$(basename "$url")

    if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
        echo "Error: Neither sha256sum nor shasum found." >&2
        exit 1
    fi

    # Not declared local: the EXIT trap fires after this function returns,
    # when a local would be out of scope (fatal under set -u). The success
    # path removes TMP_DIR explicitly, since a trap cannot run after exec.
    TMP_DIR=$(mktemp -d)
    trap 'rm -rf -- "$TMP_DIR"' EXIT

    echo "[*] Downloading ${label} ${asset_name}..."
    curl -fsL "$url" -o "${TMP_DIR}/${asset_name}" || {
        echo "Error: Failed to download ${url}" >&2
        exit 1
    }

    if [[ -n "$sums_url" ]]; then
        echo "[*] Downloading checksums for ${label}..."
        curl -fsL "$sums_url" -o "${TMP_DIR}/SHA256SUMS" || {
            echo "Error: Failed to download checksums from ${sums_url}" >&2
            exit 1
        }

        extract_expected_hash "$asset_name" "$sums_format" "${TMP_DIR}/SHA256SUMS"

        if [[ -z "$EXPECTED_HASH" ]]; then
            echo "[!] WARNING: No checksum entry found for ${asset_name}." >&2
            if [[ "$FORCE" != true ]]; then
                echo "[!] ERROR: Aborting because the checksum could not be verified. Use -f or --force to override." >&2
                exit 1
            fi
            echo "[!] WARNING: Continuing without checksum verification due to --force." >&2
        else
            echo "[*] Verifying checksum..."
            computed_hash=$(hash_file "${TMP_DIR}/${asset_name}")
            if [[ "$computed_hash" != "$EXPECTED_HASH" ]]; then
                if [[ "$FORCE" == true ]]; then
                    echo "[!] WARNING: Checksum verification failed, continuing due to --force." >&2
                else
                    echo "[!] ERROR: Checksum verification failed for ${asset_name}! Use -f or --force to override." >&2
                    exit 1
                fi
            else
                echo "${asset_name}: OK"
            fi
        fi
    else
        echo "[!] WARNING: No checksums file found for ${label}." >&2
        if [[ "$FORCE" != true ]]; then
            echo "[!] ERROR: Aborting because the checksum could not be verified. Use -f or --force to override." >&2
            exit 1
        fi
    fi

    echo "[*] Extracting ${label} binary to ${INSTALL_DIR}..."
    mkdir -p "$INSTALL_DIR"
    if [[ "$asset_name" == *.tar.gz ]]; then
        tar -xzf "${TMP_DIR}/${asset_name}" -C "$TMP_DIR"
    elif [[ "$asset_name" == *.tar.bz2 ]]; then
        tar -xjf "${TMP_DIR}/${asset_name}" -C "$TMP_DIR"
    elif [[ "$asset_name" == *.zip ]]; then
        unzip -q "${TMP_DIR}/${asset_name}" -d "$TMP_DIR"
    else
        echo "Error: Unsupported archive format: ${asset_name}" >&2
        exit 1
    fi

    extracted_bin=$(find "$TMP_DIR" -type f -name "$bin_name" | head -n 1) || true
    if [[ -z "$extracted_bin" ]]; then
        echo "Error: ${bin_name} binary not found inside downloaded archive." >&2
        exit 1
    fi

    install -m 755 "$extracted_bin" "$dest"
    echo "[+] Successfully installed ${label} to ${dest}"

    rm -rf -- "$TMP_DIR"
    trap - EXIT
    TMP_DIR=""
}

is_already_latest() {
    # $1 = binary path; compares its --version against $LATEST_VERSION.
    local bin="$1" current=""
    if [[ -x "$bin" ]]; then
        current=$(installed_version "$bin")
        if [[ -n "$current" && "$current" == "$LATEST_VERSION" ]]; then
            return 0
        fi
    fi
    return 1
}

ensure_xmrig() {
    if [[ -x "$XMRIG_BIN" && "$UPDATE_ALL" != true && "$UPDATE_XMRIG" != true ]]; then
        return 0
    fi

    echo "[*] Checking latest xmrig release..."
    fetch_latest_release "$XMRIG_REPO"
    json_latest_version

    if [[ -x "$XMRIG_BIN" ]] && is_already_latest "$XMRIG_BIN"; then
        echo "[*] xmrig ${LATEST_VERSION} is already installed, skipping download."
        return 0
    fi

    local asset_url sums_url
    find_release_url "${OS_PATTERN}[^\"]+${XMRIG_ARCH_PATTERN}[^\"]*\.(tar\.gz|zip)"
    asset_url="$FOUND_URL"
    if [[ -z "$asset_url" ]]; then
        echo "Error: Could not find an xmrig release asset matching ${OS_PATTERN}-${XMRIG_ARCH_PATTERN}." >&2
        exit 1
    fi
    find_release_url "SHA256SUMS"
    sums_url="$FOUND_URL"

    download_and_install "$asset_url" "$sums_url" "standard" "xmrig" "$XMRIG_BIN" "xmrig"
}

ensure_p2pool() {
    if [[ -x "$P2POOL_BIN" && "$UPDATE_ALL" != true && "$UPDATE_P2POOL" != true ]]; then
        return 0
    fi

    echo "[*] Checking latest p2pool release..."
    fetch_latest_release "$P2POOL_REPO"
    json_latest_version

    if [[ -x "$P2POOL_BIN" ]] && is_already_latest "$P2POOL_BIN"; then
        echo "[*] p2pool ${LATEST_VERSION} is already installed, skipping download."
        return 0
    fi

    local asset_url sums_url
    find_release_url "${OS_PATTERN}[^\"]+${P2POOL_ARCH_PATTERN}[^\"]*\.tar\.gz"
    asset_url="$FOUND_URL"
    if [[ -z "$asset_url" ]]; then
        echo "Error: Could not find a p2pool release asset matching ${OS_PATTERN}-${P2POOL_ARCH_PATTERN}." >&2
        exit 1
    fi
    find_release_url "sha256sums[^\"]*"
    sums_url="$FOUND_URL"

    download_and_install "$asset_url" "$sums_url" "p2pool" "p2pool" "$P2POOL_BIN" "p2pool"
}

ensure_monerod() {
    if [[ -x "$MONEROD_BIN" && "$UPDATE_ALL" != true && "$UPDATE_MONEROD" != true ]]; then
        return 0
    fi

    # Monero publishes no binary assets on GitHub; the release tag gives
    # the version and the tarballs live on downloads.getmonero.org.
    echo "[*] Checking latest Monero release..."
    fetch_latest_release "$MONERO_REPO"
    json_latest_version

    if [[ -x "$MONEROD_BIN" ]] && is_already_latest "$MONEROD_BIN"; then
        echo "[*] monerod ${LATEST_VERSION} is already installed, skipping download."
        return 0
    fi

    local asset_name
    asset_name="monero-${MONERO_PLATFORM}-v${LATEST_VERSION}.tar.bz2"

    download_and_install "${MONERO_CLI_BASE}/${asset_name}" "$MONERO_HASHES_URL" \
        "standard" "monerod" "$MONEROD_BIN" "monerod"
}

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------
# Print the value of key=value in a config file (last occurrence wins,
# comments/whitespace/quotes stripped), or nothing if unset.
config_value() {
    local file="$1" key="$2" line=""
    line=$(grep -E "^[[:space:]]*${key}[[:space:]]*=" "$file" | tail -n 1) || true
    if [[ -n "$line" ]]; then
        line="${line#*=}"
        echo "$line" | sed -E 's/[[:space:]]+#.*$//; s/^[[:space:]]+//; s/[[:space:]]+$//; s/^"(.*)"$/\1/'
    fi
}

validate_selected_configs() {
    local missing=""

    if [[ "$RUN_XMRIG" == true && ! -f "$XMRIG_CONFIG" ]]; then
        missing="${missing}
  ${XMRIG_CONFIG} (xmrig)"
    fi
    if [[ "$RUN_MONEROD" == true && ! -f "$MONEROD_CONFIG" ]]; then
        missing="${missing}
  ${MONEROD_CONFIG} (monerod)"
    fi
    if [[ "$RUN_P2POOL" == true && ! -f "$P2POOL_CONFIG" ]]; then
        missing="${missing}
  ${P2POOL_CONFIG} (p2pool)"
    fi

    if [[ -n "$missing" ]]; then
        echo "Error: Required configuration file(s) not found:${missing}" >&2
        if [[ "$RUN_XMRIG" == true && "$XMRIG_CONFIG" == "${INSTALL_DIR}/xmrig.json" \
           && -f "${INSTALL_DIR}/config.json" ]]; then
            echo "Hint: ${INSTALL_DIR}/config.json exists; rename it to ${INSTALL_DIR}/xmrig.json." >&2
        fi
        exit 1
    fi
}

# ---------------------------------------------------------------------------
# Process supervision
# ---------------------------------------------------------------------------
port_open() {
    (exec 3<>"/dev/tcp/$1/$2") 2>/dev/null
}

any_child_dead() {
    local pid
    for pid in $CHILD_PIDS; do
        if ! kill -0 "$pid" 2>/dev/null; then
            DEAD_PID="$pid"
            return 0
        fi
    done
    return 1
}

child_status() {
    CHILD_STATUS=0
    wait "$1" 2>/dev/null || CHILD_STATUS=$?
}

stop_children() {
    local pid
    for pid in $CHILD_PIDS; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    for pid in $CHILD_PIDS; do
        wait "$pid" 2>/dev/null || true
    done
    CHILD_PIDS=""
}

fail_stack() {
    echo "Error: $1" >&2
    stop_children
    exit 1
}

handle_signal() {
    local code="$1"
    trap - INT TERM
    echo
    echo "[*] Shutting down..."
    stop_children
    exit "$code"
}

wait_ready() {
    local label="$1" host="$2" port="$3" waited=0

    echo "[*] Waiting for ${label} on ${host}:${port} ..."
    while [[ $waited -lt $READY_TIMEOUT ]]; do
        if any_child_dead; then
            child_status "$DEAD_PID"
            fail_stack "${label} (pid ${DEAD_PID}) exited with status ${CHILD_STATUS} before becoming ready."
        fi
        if port_open "$host" "$port"; then
            echo "[+] ${label} is accepting connections on ${host}:${port}."
            return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done
    fail_stack "Timed out after ${READY_TIMEOUT}s waiting for ${label} on ${host}:${port}."
}

launch_component() {
    # Remaining arguments are the command to run in the background.
    local label="$1"
    shift
    echo "[*] Launching ${label}: $*"
    "$@" &
    CHILD_PIDS="${CHILD_PIDS} $!"
}

monitor_stack() {
    local pid
    echo "[*] All selected components are running. Press Ctrl-C to stop."
    while true; do
        for pid in $CHILD_PIDS; do
            if ! kill -0 "$pid" 2>/dev/null; then
                child_status "$pid"
                echo "[!] Component (pid ${pid}) exited with status ${CHILD_STATUS}; stopping the stack." >&2
                stop_children
                exit "$CHILD_STATUS"
            fi
        done
        sleep 1
    done
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# No component selected for launch: --update alone updates the named
# component(s) (or all of them) and exits; anything else is a usage error.
if [[ "$RUN_XMRIG" != true && "$RUN_MONEROD" != true && "$RUN_P2POOL" != true ]]; then
    if [[ "$UPDATE_ALL" == true || "$UPDATE_MONEROD" == true || "$UPDATE_P2POOL" == true || "$UPDATE_XMRIG" == true ]]; then
        detect_platform
        if [[ "$UPDATE_ALL" == true || "$UPDATE_MONEROD" == true ]]; then ensure_monerod; fi
        if [[ "$UPDATE_ALL" == true || "$UPDATE_P2POOL" == true ]]; then ensure_p2pool; fi
        if [[ "$UPDATE_ALL" == true || "$UPDATE_XMRIG" == true ]]; then ensure_xmrig; fi
        if [[ "$UPDATE_ALL" == true ]]; then
            echo "[+] All components are up to date."
        else
            echo "[+] Requested component(s) are up to date."
        fi
        exit 0
    fi
    echo "Error: No component selected. Use -m/--monerod, -p/--p2pool and/or -x/--xmrig." >&2
    usage 1 >&2
fi

# Fail fast on missing configs, before downloading anything.
validate_selected_configs

detect_platform

# Components named via --update are refreshed (skipping any already at
# the latest version) whether or not they are being launched; selected
# components that were not named are downloaded only if missing.
if [[ "$RUN_MONEROD" == true || "$UPDATE_MONEROD" == true || "$UPDATE_ALL" == true ]]; then ensure_monerod; fi
if [[ "$RUN_P2POOL" == true || "$UPDATE_P2POOL" == true || "$UPDATE_ALL" == true ]]; then ensure_p2pool; fi
if [[ "$RUN_XMRIG" == true || "$UPDATE_XMRIG" == true || "$UPDATE_ALL" == true ]]; then ensure_xmrig; fi

selected_count=0
if [[ "$RUN_MONEROD" == true ]]; then selected_count=$((selected_count + 1)); fi
if [[ "$RUN_P2POOL" == true ]]; then selected_count=$((selected_count + 1)); fi
if [[ "$RUN_XMRIG" == true ]]; then selected_count=$((selected_count + 1)); fi

# Interactive terminal: hand off to the xmrmine_tui.py console (Python
# supervisor daemon + curses client). The daemon owns the programs on
# PTYs and survives /close, so rerunning this script reattaches to them;
# CLI flags for already-running programs are left as-is by the daemon,
# flags for missing ones launch them. PYTHON_BIN may be preset to pick
# a specific interpreter. Everything below is the legacy path used for
# --no-tui and non-terminal stdio.
if [[ "$NO_TUI" != true && -t 0 && -t 1 ]]; then
    PYTHON_BIN="${PYTHON_BIN:-}"
    if [[ -z "$PYTHON_BIN" ]]; then
        PYTHON_BIN="$(command -v python3 || true)"
    fi
    if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
        PYTHON_BIN="/usr/bin/python3"
    fi

    case "$0" in
        */*) script_src="$0" ;;
        *)   script_src="$(command -v "$0" 2>/dev/null || printf '%s' "$0")" ;;
    esac
    SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$script_src")" 2>/dev/null && pwd || printf '.')"
    TUI_PY="${SCRIPT_DIR}/xmrmine_tui.py"
    if [[ ! -f "$TUI_PY" && -f "${INSTALL_DIR}/xmrmine_tui.py" ]]; then
        TUI_PY="${INSTALL_DIR}/xmrmine_tui.py"
    fi
    if [[ ! -f "$TUI_PY" ]]; then
        echo "Error: xmrmine_tui.py not found next to $(basename "$0") (expected ${SCRIPT_DIR}/xmrmine_tui.py). Use --no-tui for legacy mode." >&2
        exit 1
    fi
    if ! "$PYTHON_BIN" -c 'import curses, pty, selectors' 2>/dev/null; then
        echo "Error: $PYTHON_BIN lacks the curses/pty/selectors modules the TUI needs. Use --no-tui for legacy mode." >&2
        exit 1
    fi

    tui_args=()
    if [[ "$RUN_MONEROD" == true ]]; then
        tui_args+=(--initial-name monerod --initial-bin "$MONEROD_BIN" --initial-config "$MONEROD_CONFIG")
    fi
    if [[ "$RUN_P2POOL" == true ]]; then
        tui_args+=(--initial-name p2pool --initial-bin "$P2POOL_BIN" --initial-config "$P2POOL_CONFIG")
    fi
    if [[ "$RUN_XMRIG" == true ]]; then
        tui_args+=(--initial-name xmrig --initial-bin "$XMRIG_BIN" --initial-config "$XMRIG_CONFIG")
    fi
    exec "$PYTHON_BIN" "$TUI_PY" "${tui_args[@]}"
fi

# Legacy path: a single component is launched directly (the script
# replaces itself with it, with no staggering or supervision); two or
# more use the supervised staggered startup below.
if [[ $selected_count -eq 1 ]]; then
    if [[ "$RUN_MONEROD" == true ]]; then
        echo "[*] Launching monerod: $MONEROD_BIN --config-file $MONEROD_CONFIG"
        exec "$MONEROD_BIN" --config-file "$MONEROD_CONFIG"
    elif [[ "$RUN_P2POOL" == true ]]; then
        echo "[*] Launching p2pool: $P2POOL_BIN --params-file $P2POOL_CONFIG"
        exec "$P2POOL_BIN" --params-file "$P2POOL_CONFIG"
    else
        echo "[*] Launching xmrig: $XMRIG_BIN -c $XMRIG_CONFIG"
        exec "$XMRIG_BIN" -c "$XMRIG_CONFIG"
    fi
fi

trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

if [[ "$RUN_MONEROD" == true ]]; then
    launch_component "monerod" "$MONEROD_BIN" --config-file "$MONEROD_CONFIG"

    rpc_host=$(config_value "$MONEROD_CONFIG" "rpc-bind-ip")
    if [[ -z "$rpc_host" || "$rpc_host" == "0.0.0.0" ]]; then
        rpc_host="127.0.0.1"
    fi
    rpc_port=$(config_value "$MONEROD_CONFIG" "rpc-bind-port")
    if [[ -z "$rpc_port" ]]; then
        rpc_port="18081"
    fi
    wait_ready "monerod RPC" "$rpc_host" "$rpc_port"
fi

if [[ "$RUN_P2POOL" == true ]]; then
    launch_component "p2pool" "$P2POOL_BIN" --params-file "$P2POOL_CONFIG"

    stratum=$(config_value "$P2POOL_CONFIG" "stratum")
    stratum="${stratum%%,*}"
    stratum_host="127.0.0.1"
    stratum_port="3333"
    if [[ -n "$stratum" ]]; then
        if [[ "$stratum" == *:* ]]; then
            stratum_host="${stratum%:*}"
            stratum_port="${stratum##*:}"
            if [[ -z "$stratum_host" || "$stratum_host" == "0.0.0.0" ]]; then
                stratum_host="127.0.0.1"
            fi
        else
            stratum_port="$stratum"
        fi
    fi
    wait_ready "p2pool stratum" "$stratum_host" "$stratum_port"
fi

if [[ "$RUN_XMRIG" == true ]]; then
    launch_component "xmrig" "$XMRIG_BIN" -c "$XMRIG_CONFIG"
fi

monitor_stack
