#!/usr/bin/env bash
# ============================================================================
# OnionMint Universal Native Compute Worker Installer (macOS & Linux)
# Auto-detects:
#   - macOS arm64 Apple Silicon (Metal + LaunchAgent)
#   - Linux NVIDIA CUDA / AMD-Intel Vulkan / CPU (+ systemd user service)
#   - Tor .onion SOCKS5 routing (127.0.0.1:9050)
#   - Tier-1 GGUF & SD-Turbo starter weights/configs
# Usage:
#   curl -fsSL https://onionmint.com/api/scripts/install.sh | bash -s -- \
#     --url https://onionmint.com --invite <INVITE_TOKEN> --household <WALLET_KEY>
# ============================================================================
set -euo pipefail

COORDINATOR_URL="${ONIONMINT_URL:-https://onionmint.com}"
INVITE_TOKEN="${ONIONMINT_INVITE:-}"
ROOM_CODE="${ONIONMINT_ROOM_CODE:-}"
HOUSEHOLD_ID="${ONIONMINT_HOUSEHOLD:-default-household}"
WORKER_NAME="${ONIONMINT_WORKER_NAME:-}"
LIMIT_PCT="${ONIONMINT_LIMIT_PCT:-100}"
RPC_PORT="${ONIONMINT_RPC_PORT:-50052}"
TOR_SOCKS5="${ONIONMINT_TOR_SOCKS5:-}"
INSTALL_DIR="${ONIONMINT_WORKER_DIR:-$HOME/.onionmint-worker}"
MODELS_DIR="$INSTALL_DIR/models"
BIN_DIR="$INSTALL_DIR/bin"
VENV_DIR="$INSTALL_DIR/.venv"
CLI_MODELS_DIR_SET=0
SKIP_WEIGHTS=0
NO_SERVICE=0
START_FOREGROUND=0
NON_INTERACTIVE=0
START_NOW=1
ENABLE_LINGER=0
DRY_RUN=0
DO_UNINSTALL=0
CLI_HOUSEHOLD_SET=0
CLI_NAME_SET=0
CLI_LIMIT_SET=0

# Support both flags and legacy positional args ($1=url, $2=household, $3=invite)
if [ "$#" -gt 0 ] && [[ "${1:-}" != --* ]]; then
  COORDINATOR_URL="$1"
  shift
  if [ "$#" -gt 0 ] && [[ "${1:-}" != --* ]]; then
    HOUSEHOLD_ID="$1"
    shift
  fi
  if [ "$#" -gt 0 ] && [[ "${1:-}" != --* ]]; then
    INVITE_TOKEN="$1"
    shift
  fi
fi

while [ "$#" -gt 0 ]; do
  case "$1" in
    --url|--hub)
      COORDINATOR_URL="${2:?Missing $1 value}"
      shift 2
      ;;
    --prefix)
      INSTALL_DIR="${2:?Missing --prefix value}"
      BIN_DIR="$INSTALL_DIR/bin"
      VENV_DIR="$INSTALL_DIR/.venv"
      if [ "$CLI_MODELS_DIR_SET" -eq 0 ]; then
        MODELS_DIR="$INSTALL_DIR/models"
      fi
      shift 2
      ;;
    --invite|--token)
      INVITE_TOKEN="${2:?Missing --invite value}"
      shift 2
      ;;
    --room-code)
      ROOM_CODE="${2:?Missing --room-code value}"
      shift 2
      ;;
    --household|--wallet|--account-key)
      HOUSEHOLD_ID="${2:?Missing --household value}"
      CLI_HOUSEHOLD_SET=1
      shift 2
      ;;
    --name)
      WORKER_NAME="${2:?Missing --name value}"
      CLI_NAME_SET=1
      shift 2
      ;;
    --limit)
      LIMIT_PCT="${2:?Missing --limit value}"
      CLI_LIMIT_SET=1
      shift 2
      ;;
    --rpc-port)
      RPC_PORT="${2:?Missing --rpc-port value}"
      shift 2
      ;;
    --socks5|--tor-socks5)
      TOR_SOCKS5="${2:?Missing --socks5 value}"
      shift 2
      ;;
    --tor)
      TOR_SOCKS5="${TOR_SOCKS5:-socks5h://127.0.0.1:9050}"
      shift
      ;;
    --models-dir)
      MODELS_DIR="${2:?Missing --models-dir value}"
      CLI_MODELS_DIR_SET=1
      shift 2
      ;;
    --skip-weights)
      SKIP_WEIGHTS=1
      shift
      ;;
    --no-service)
      NO_SERVICE=1
      shift
      ;;
    --foreground)
      START_FOREGROUND=1
      shift
      ;;
    -y|--yes|--non-interactive)
      NON_INTERACTIVE=1
      shift
      ;;
    --standby)
      START_NOW=0
      shift
      ;;
    --enable-linger)
      ENABLE_LINGER=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --uninstall)
      DO_UNINSTALL=1
      shift
      ;;
    -h|--help)
      cat <<USAGE
OnionMint Universal Worker Installer
Options:
  --url, --hub <URL>    Coordinator URL (https://onionmint.com or http://<v3>.onion)
  --prefix <DIR>        Installation prefix directory (default: ~/.onionmint-worker)
  --invite <TOKEN>      Enrollment / WAN invite token
  --room-code <WORDS>   Private Friend Room 6-word invite code
  --household <KEY>     16-digit OnionMint account key or household label
  --name <LABEL>        Friendly worker device label
  --limit <10-100>      Compute power cap percentage (default: 100)
  --socks5 <PROXY>      Tor SOCKS5 proxy URL (auto-enabled for .onion URLs)
  --tor                 Shortcut for --socks5 socks5h://127.0.0.1:9050
  --skip-weights        Skip downloading Tier-1 GGUF & SD-Turbo starter weights
  --no-service          Do not install macOS LaunchAgent / Linux systemd user service
  --foreground          Run worker in foreground after installation
  --dry-run             Print planned installation/uninstall steps without modifying disk
  --uninstall           Stop service and remove OnionMint worker files under --prefix
USAGE
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

OS_NAME="$(uname -s)"
ARCH="$(uname -m)"

if [ "$DO_UNINSTALL" -eq 1 ]; then
  if [ -z "$INSTALL_DIR" ] || [ "$INSTALL_DIR" = "/" ]; then
    echo "Refusing to uninstall unsafe prefix: '$INSTALL_DIR'" >&2
    exit 1
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] Would stop/remove OnionMint worker service and delete $INSTALL_DIR"
    exit 0
  fi
  echo "Uninstalling OnionMint worker from $INSTALL_DIR..."
  if [ "$OS_NAME" = "Darwin" ]; then
    PLIST_PATH="$HOME/Library/LaunchAgents/com.onionmint.worker.plist"
    launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
    rm -f "$PLIST_PATH"
  elif [ "$OS_NAME" = "Linux" ] && command -v systemctl >/dev/null 2>&1; then
    UNIT_PATH="$HOME/.config/systemd/user/onionmint-worker.service"
    if [ "$(id -u)" -ne 0 ] && systemctl --user show-environment >/dev/null 2>&1; then
      systemctl --user disable --now onionmint-worker.service >/dev/null 2>&1 || true
      rm -f "$UNIT_PATH"
      systemctl --user daemon-reload >/dev/null 2>&1 || true
    else
      rm -f "$UNIT_PATH"
    fi
  fi
  rm -rf "$INSTALL_DIR"
  echo "OnionMint worker uninstalled from $INSTALL_DIR."
  exit 0
fi

# Auto-enable Tor SOCKS5 if coordinator URL is a .onion address
if [ -z "$TOR_SOCKS5" ] && [[ "$COORDINATOR_URL" == *".onion"* ]]; then
  TOR_SOCKS5="socks5h://127.0.0.1:9050"
fi

# Detect hardware accelerator backend: Metal (macOS arm64), CUDA (NVIDIA), Vulkan (AMD/Intel), or CPU
ACCEL_BACKEND="cpu"
CMAKE_ACCEL_FLAGS=""
if [ "$OS_NAME" = "Darwin" ]; then
  if [ "$ARCH" = "arm64" ]; then
    ACCEL_BACKEND="metal"
    CMAKE_ACCEL_FLAGS="-DGGML_METAL=ON"
  else
    ACCEL_BACKEND="cpu"
  fi
elif [ "$OS_NAME" = "Linux" ]; then
  if command -v nvidia-smi >/dev/null 2>&1 || command -v nvcc >/dev/null 2>&1; then
    if command -v nvcc >/dev/null 2>&1 || [ -d /usr/local/cuda ]; then
      ACCEL_BACKEND="cuda"
      CMAKE_ACCEL_FLAGS="-DGGML_CUDA=ON"
    else
      ACCEL_BACKEND="cuda-driver-cpu-rpc"
    fi
  elif command -v vulkaninfo >/dev/null 2>&1 || [ -e /dev/dri/renderD128 ]; then
    if pkg-config --exists vulkan 2>/dev/null || [ -f /usr/include/vulkan/vulkan.h ]; then
      ACCEL_BACKEND="vulkan"
      CMAKE_ACCEL_FLAGS="-DGGML_VULKAN=ON"
    else
      ACCEL_BACKEND="vulkan-ready-cpu"
    fi
  fi
fi

echo "============================================================"
echo " OnionMint Native Compute Worker Installer"
echo " OS / Arch   : $OS_NAME ($ARCH)"
echo " Accelerator : $ACCEL_BACKEND"
echo " Coordinator : $COORDINATOR_URL"
echo " Install Dir : $INSTALL_DIR"
if [ -n "$TOR_SOCKS5" ]; then
  echo " Tor SOCKS5  : $TOR_SOCKS5"
fi
echo "============================================================"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] Planned Python venv : $VENV_DIR (numpy, websockets, httpx[socks], PySocks)"
  echo "[dry-run] Planned worker modules : __init__.py agent.py wan_agent.py smart_idle.py pipeline_stage.py gguf_header.py gguf_stage.py gamer_pause.py diffusion_stage.py client_head_tail.py p2p_transport.py dag_stage.py tee_probe.py"
  echo "[dry-run] Planned models dir  : $MODELS_DIR (skip_weights=$SKIP_WEIGHTS)"
  echo "[dry-run] Planned service     : $([ "$NO_SERVICE" -eq 1 ] && echo 'disabled (--no-service)' || echo 'systemd --user / LaunchAgent')"
  echo "[dry-run] No files or services modified."
  exit 0
fi

# Interactive guided setup via /dev/tty (works even when piped via `curl ... | bash`)
if [ "$NON_INTERACTIVE" -eq 0 ] && [ -r /dev/tty ] && [ -w /dev/tty ]; then
  echo ""
  echo "Interactive Setup (press Enter to keep defaults; pass -y to skip prompts):"

  if [ "$CLI_HOUSEHOLD_SET" -eq 0 ] && [ "$HOUSEHOLD_ID" = "default-household" ]; then
    printf "  1) 16-digit OnionMint Account Key (XXXX-XXXX-XXXX-XXXX) [Enter to skip]: " >/dev/tty
    IFS= read -r _in_key </dev/tty || true
    _clean_key="$(printf '%s' "${_in_key:-}" | tr -d '[:space:]')"
    if [ -n "$_clean_key" ]; then
      HOUSEHOLD_ID="$_clean_key"
    fi
  fi

  if [ "$CLI_NAME_SET" -eq 0 ] && [ -z "$WORKER_NAME" ]; then
    _def_host="$(hostname 2>/dev/null || echo 'onionmint-node')"
    printf "  2) Friendly device name [%s]: " "$_def_host" >/dev/tty
    IFS= read -r _in_name </dev/tty || true
    if [ -n "${_in_name:-}" ]; then
      WORKER_NAME="$_in_name"
    else
      WORKER_NAME="$_def_host"
    fi
  fi

  if [ "$CLI_LIMIT_SET" -eq 0 ]; then
    printf "  3) Compute power cap %% — (1) Eco 25%%, (2) Balanced 50%%, (3) Max 100%%, or 10-100 [50]: " >/dev/tty
    IFS= read -r _in_cap </dev/tty || true
    case "${_in_cap:-}" in
      ""|2) LIMIT_PCT=50 ;;
      1) LIMIT_PCT=25 ;;
      3) LIMIT_PCT=100 ;;
      *)
        if [[ "$_in_cap" =~ ^[0-9]+$ ]] && [ "$_in_cap" -ge 10 ] && [ "$_in_cap" -le 100 ]; then
          LIMIT_PCT="$_in_cap"
        else
          LIMIT_PCT=50
        fi
        ;;
    esac
  fi

  if [ "$OS_NAME" = "Linux" ] && command -v loginctl >/dev/null 2>&1 && [ "$NO_SERVICE" -eq 0 ]; then
    printf "  4) Auto-start on boot even before desktop login (systemd linger)? [Y/n]: " >/dev/tty
    IFS= read -r _in_linger </dev/tty || true
    case "${_in_linger:-Y}" in
      n|N|no|NO) ENABLE_LINGER=0 ;;
      *) ENABLE_LINGER=1 ;;
    esac
  fi

  if [ "$NO_SERVICE" -eq 0 ] && [ "$START_FOREGROUND" -eq 0 ]; then
    printf "  5) Start sharing compute in background right now? [Y/n]: " >/dev/tty
    IFS= read -r _in_start </dev/tty || true
    case "${_in_start:-Y}" in
      n|N|no|NO) START_NOW=0 ;;
      *) START_NOW=1 ;;
    esac
  fi

  echo ""
  echo "  -> Account Key : $HOUSEHOLD_ID"
  echo "  -> Device Name : ${WORKER_NAME:-$(hostname 2>/dev/null || echo node)}"
  echo "  -> Power Cap   : ${LIMIT_PCT}%"
  echo "  -> Start Now   : $([ "$START_NOW" -eq 1 ] && echo 'Yes (background service)' || echo 'No (installed in Standby)')"
  echo ""
fi

rm -rf "$INSTALL_DIR/ergogrid"
mkdir -p "$BIN_DIR" "$MODELS_DIR/gguf" "$MODELS_DIR/sd-turbo" "$INSTALL_DIR/onionmint/worker" "$INSTALL_DIR/logs"

# 1. Install base build/runtime dependencies
echo "[1/5] Checking system prerequisites..."
if [ "$OS_NAME" = "Darwin" ]; then
  if ! xcode-select -p >/dev/null 2>&1; then
    echo "NOTE: Xcode Command Line Tools missing; attempting xcode-select --install..."
    xcode-select --install || true
  fi
  if command -v brew >/dev/null 2>&1; then
    brew list cmake >/dev/null 2>&1 || brew install cmake >/dev/null 2>&1 || true
    brew list python3 >/dev/null 2>&1 || brew install python3 >/dev/null 2>&1 || true
  fi
elif [ "$OS_NAME" = "Linux" ] && command -v apt-get >/dev/null 2>&1; then
  if ! command -v cmake >/dev/null 2>&1 || ! command -v g++ >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
    APT_RUN=""
    if [ "$(id -u)" -eq 0 ]; then
      APT_RUN="apt-get"
    elif command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
      APT_RUN="sudo apt-get"
    fi
    if [ -n "$APT_RUN" ]; then
      $APT_RUN update -qq || true
      ${APT_RUN%apt-get} env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
        build-essential cmake git python3 python3-venv python3-pip curl wget || true
    else
      echo "NOTE: Non-root user without passwordless sudo; skipping apt-get system package install."
    fi
  fi
fi

# 2. Create Python virtual environment & install worker dependencies
echo "[2/5] Setting up Python environment & worker dependencies..."
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --quiet --upgrade pip || true
"$VENV_DIR/bin/pip" install --quiet "numpy>=1.24.0" "websockets>=12.0" "httpx[socks]>=0.27.0" "PySocks>=1.7.1"

touch "$INSTALL_DIR/onionmint/__init__.py" "$INSTALL_DIR/onionmint/worker/__init__.py"

CURL_PROXY_ARGS=()
if [ -n "$TOR_SOCKS5" ]; then
  CURL_PROXY_ARGS=(--socks5-hostname "${TOR_SOCKS5#socks5h://}" )
  if [[ "$TOR_SOCKS5" == socks5://* ]]; then
    CURL_PROXY_ARGS=(--socks5 "${TOR_SOCKS5#socks5://}")
  fi
fi

fetch_url() {
  local src_url="$1"
  local dest_path="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL ${CURL_PROXY_ARGS[@]+"${CURL_PROXY_ARGS[@]}"} "$src_url" -o "$dest_path"
  else
    wget -qO "$dest_path" "$src_url"
  fi
}

WORKER_MODULES=(
  __init__.py
  agent.py
  wan_agent.py
  smart_idle.py
  pipeline_stage.py
  gguf_header.py
  gguf_stage.py
  gamer_pause.py
  diffusion_stage.py
  client_head_tail.py
  p2p_transport.py
  dag_stage.py
  tee_probe.py
)

# Copy from local repo if running inside checkout, otherwise fetch from Coordinator
SCRIPT_ROOT=""
if [ -n "${BASH_SOURCE[0]:-}" ]; then
  SCRIPT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-}")/.." 2>/dev/null && pwd || true)"
fi
if [ -n "$SCRIPT_ROOT" ] && [ -f "$SCRIPT_ROOT/onionmint/worker/agent.py" ] && [ -f "$SCRIPT_ROOT/onionmint/worker/wan_agent.py" ]; then
  if [ -f "$SCRIPT_ROOT/onionmint/__init__.py" ]; then
    cp "$SCRIPT_ROOT/onionmint/__init__.py" "$INSTALL_DIR/onionmint/__init__.py"
  fi
  for wf in "${WORKER_MODULES[@]}"; do
    if [ -f "$SCRIPT_ROOT/onionmint/worker/$wf" ]; then
      cp "$SCRIPT_ROOT/onionmint/worker/$wf" "$INSTALL_DIR/onionmint/worker/$wf"
    fi
  done
else
  fetch_url "${COORDINATOR_URL%/}/api/scripts/agent.py" "$INSTALL_DIR/onionmint/worker/agent.py"
  if ! fetch_url "${COORDINATOR_URL%/}/api/scripts/wan_agent.py" "$INSTALL_DIR/onionmint/worker/wan_agent.py" 2>/dev/null; then
    cat >"$INSTALL_DIR/onionmint/worker/wan_agent.py" <<'PYEOF'
#!/usr/bin/env python3
"""Fallback launcher delegating to agent.py when wan_agent.py endpoint is unavailable."""
import runpy, sys
from pathlib import Path
sys.argv[0] = str(Path(__file__).with_name("agent.py"))
runpy.run_path(sys.argv[0], run_name="__main__")
PYEOF
  fi
  fetch_url "${COORDINATOR_URL%/}/api/scripts/pipeline-stage.py" "$INSTALL_DIR/onionmint/worker/pipeline_stage.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/diffusion-stage.py" "$INSTALL_DIR/onionmint/worker/diffusion_stage.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/client-head-tail.py" "$INSTALL_DIR/onionmint/worker/client_head_tail.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/p2p-transport.py" "$INSTALL_DIR/onionmint/worker/p2p_transport.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/dag-stage.py" "$INSTALL_DIR/onionmint/worker/dag_stage.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/tee-probe.py" "$INSTALL_DIR/onionmint/worker/tee_probe.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/gguf-header.py" "$INSTALL_DIR/onionmint/worker/gguf_header.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/gguf-stage.py" "$INSTALL_DIR/onionmint/worker/gguf_stage.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/gamer-pause.py" "$INSTALL_DIR/onionmint/worker/gamer_pause.py" 2>/dev/null || true
  fetch_url "${COORDINATOR_URL%/}/api/scripts/smart-idle.py" "$INSTALL_DIR/onionmint/worker/smart_idle.py" 2>/dev/null || true
fi

# 3. Build or locate llama.cpp ggml-rpc-server with Metal / CUDA / Vulkan / CPU
echo "[3/5] Preparing native llama.cpp ggml-rpc-server ($ACCEL_BACKEND)..."
if [ ! -x "$BIN_DIR/ggml-rpc-server" ]; then
  if [ "$OS_NAME" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    if ! brew list llama.cpp >/dev/null 2>&1; then
      brew install llama.cpp >/dev/null 2>&1 || true
    fi
    BREW_RPC="$(command -v ggml-rpc-server || command -v rpc-server || true)"
    if [ -n "$BREW_RPC" ]; then
      ln -sf "$BREW_RPC" "$BIN_DIR/ggml-rpc-server"
    fi
  fi
fi

if [ "${ONIONMINT_SKIP_RPC_BUILD:-0}" -eq 0 ] && [ ! -x "$BIN_DIR/ggml-rpc-server" ] && command -v cmake >/dev/null 2>&1 && command -v git >/dev/null 2>&1; then
  rm -rf "$INSTALL_DIR/llama.cpp"
  git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "$INSTALL_DIR/llama.cpp"
  # shellcheck disable=SC2086
  cmake -S "$INSTALL_DIR/llama.cpp" -B "$INSTALL_DIR/llama.cpp/build" \
    -DGGML_RPC=ON -DBUILD_SHARED_LIBS=OFF -DCMAKE_BUILD_TYPE=Release $CMAKE_ACCEL_FLAGS
  JOBS="$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)"
  cmake --build "$INSTALL_DIR/llama.cpp/build" --target ggml-rpc-server -j "$JOBS" || \
    cmake --build "$INSTALL_DIR/llama.cpp/build" --target rpc-server -j "$JOBS"
  RPC_BUILT="$(find "$INSTALL_DIR/llama.cpp/build" -type f \( -name 'ggml-rpc-server' -o -name 'rpc-server' \) | head -n 1 || true)"
  if [ -n "$RPC_BUILT" ]; then
    cp "$RPC_BUILT" "$BIN_DIR/ggml-rpc-server"
    chmod +x "$BIN_DIR/ggml-rpc-server"
  fi
  rm -rf "$INSTALL_DIR/llama.cpp"
fi

# 4. Pull Tier-1 starter GGUF & SD-Turbo configs/weights
echo "[4/5] Preparing Tier-1 GGUF & SD-Turbo starter manifest and weights..."
cat >"$MODELS_DIR/starter-manifest.json" <<EOF
{
  "backend": "$ACCEL_BACKEND",
  "tier1_gguf": {
    "id": "Qwen2.5-0.5B-Instruct-Q4_K_M",
    "url": "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf",
    "path": "$MODELS_DIR/gguf/qwen2.5-0.5b-instruct-q4_k_m.gguf"
  },
  "tier1_image": {
    "id": "SD-Turbo",
    "config_url": "https://huggingface.co/stabilityai/sd-turbo/resolve/main/model_index.json",
    "path": "$MODELS_DIR/sd-turbo/model_index.json"
  }
}
EOF

if [ "$SKIP_WEIGHTS" -eq 0 ]; then
  GGUF_DEST="$MODELS_DIR/gguf/qwen2.5-0.5b-instruct-q4_k_m.gguf"
  SD_CFG_DEST="$MODELS_DIR/sd-turbo/model_index.json"
  if [ ! -s "$GGUF_DEST" ]; then
    echo "      Downloading Tier-1 starter GGUF (Qwen2.5-0.5B-Instruct Q4_K_M)..."
    fetch_url "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf" "$GGUF_DEST" || \
      echo "      WARNING: GGUF download deferred (network/mirror unavailable); worker will pull on demand."
  fi
  if [ ! -s "$SD_CFG_DEST" ]; then
    echo "      Downloading SD-Turbo starter model_index.json config..."
    fetch_url "https://huggingface.co/stabilityai/sd-turbo/resolve/main/model_index.json" "$SD_CFG_DEST" || \
      echo "      WARNING: SD-Turbo config fetch deferred; worker remains active for Tier-1 text/RPC."
  fi
fi

# Create unified wrapper launcher
cat >"$INSTALL_DIR/start-worker.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="$INSTALL_DIR"
export ONIONMINT_ACCEL="$ACCEL_BACKEND"
export ONIONMINT_MODELS_DIR="$MODELS_DIR"
${ROOM_CODE:+export ONIONMINT_ROOM_CODE="$ROOM_CODE"}
${TOR_SOCKS5:+export ALL_PROXY="$TOR_SOCKS5"}
${TOR_SOCKS5:+export ONIONMINT_TOR_SOCKS5="$TOR_SOCKS5"}
exec "$VENV_DIR/bin/python" -m onionmint.worker.wan_agent \\
  --url "$COORDINATOR_URL" \\
  --invite "$INVITE_TOKEN" \\
  --household "$HOUSEHOLD_ID" \\
  ${WORKER_NAME:+--name "$WORKER_NAME"} \\
  --rpc-port "$RPC_PORT" \\
  --limit "$LIMIT_PCT" \\
  ${BIN_DIR:+--rpc-bin "$BIN_DIR/ggml-rpc-server"}
EOF
chmod +x "$INSTALL_DIR/start-worker.sh"

# 5. Install OS background service (macOS LaunchAgent or Linux systemd --user)
echo "[5/5] Configuring background worker service..."
if [ "$NO_SERVICE" -eq 0 ]; then
  if [ "$OS_NAME" = "Darwin" ]; then
    PLIST_DIR="$HOME/Library/LaunchAgents"
    PLIST_PATH="$PLIST_DIR/com.onionmint.worker.plist"
    mkdir -p "$PLIST_DIR"
    cat >"$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.onionmint.worker</string>
  <key>ProgramArguments</key>
  <array>
    <string>$INSTALL_DIR/start-worker.sh</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$INSTALL_DIR/logs/worker.out.log</string>
  <key>StandardErrorPath</key>
  <string>$INSTALL_DIR/logs/worker.err.log</string>
</dict>
</plist>
EOF
    launchctl unload "$PLIST_PATH" >/dev/null 2>&1 || true
    launchctl load -w "$PLIST_PATH" >/dev/null 2>&1 || true
    echo "      Installed macOS LaunchAgent: $PLIST_PATH"
  elif [ "$OS_NAME" = "Linux" ] && command -v systemctl >/dev/null 2>&1; then
    UNIT_DIR="$HOME/.config/systemd/user"
    mkdir -p "$UNIT_DIR"
    cat >"$UNIT_DIR/onionmint-worker.service" <<EOF
[Unit]
Description=OnionMint Native Compute Worker ($ACCEL_BACKEND)
After=network-online.target

[Service]
Type=simple
ExecStart=$INSTALL_DIR/start-worker.sh
Restart=always
RestartSec=4

[Install]
WantedBy=default.target
EOF
    if [ "$(id -u)" -ne 0 ] && systemctl --user show-environment >/dev/null 2>&1; then
      systemctl --user daemon-reload >/dev/null 2>&1 || true
      if [ "$ENABLE_LINGER" -eq 1 ] && command -v loginctl >/dev/null 2>&1; then
        loginctl enable-linger "$USER" >/dev/null 2>&1 || (command -v sudo >/dev/null 2>&1 && sudo -n loginctl enable-linger "$USER" >/dev/null 2>&1) || true
      fi
      if [ "$START_NOW" -eq 1 ]; then
        systemctl --user enable --now onionmint-worker.service >/dev/null 2>&1 || true
        systemctl --user restart onionmint-worker.service >/dev/null 2>&1 || true
        echo "      Installed & started Linux systemd user service: $UNIT_DIR/onionmint-worker.service"
      else
        systemctl --user disable --now onionmint-worker.service >/dev/null 2>&1 || true
        echo "      Installed Linux systemd user service in Standby (not started yet): $UNIT_DIR/onionmint-worker.service"
      fi
    else
      echo "      Wrote systemd user unit (systemd user bus unavailable or running as root): $UNIT_DIR/onionmint-worker.service"
    fi
  fi
fi

echo ""
echo "============================================================"
echo " OnionMint Worker Installed ($OS_NAME / $ACCEL_BACKEND)"
echo " Account Key : $HOUSEHOLD_ID"
echo " Power Cap   : ${LIMIT_PCT}%"
if [ "$OS_NAME" = "Linux" ] && [ "$NO_SERVICE" -eq 0 ]; then
  if [ "$START_NOW" -eq 1 ]; then
    echo " Status      : Running in background (onionmint-worker.service)"
  else
    echo " Status      : Standby — start anytime with: systemctl --user start onionmint-worker.service"
  fi
  echo " View Logs   : journalctl --user -u onionmint-worker -f"
  echo " Pause/Start : systemctl --user stop|start onionmint-worker.service"
else
  echo " Launcher    : $INSTALL_DIR/start-worker.sh"
fi
echo " Models Dir  : $MODELS_DIR"
echo "============================================================"

if [ "$START_FOREGROUND" -eq 1 ]; then
  exec "$INSTALL_DIR/start-worker.sh"
fi
