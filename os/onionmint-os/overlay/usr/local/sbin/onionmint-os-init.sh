#!/usr/bin/env bash
# ============================================================================
# OnionMint OS — Boot-Time Privacy, Firewall, Network & Bare-Metal Worker Init
# Runs in amnesic RAM-only mode (read-only SquashFS + tmpfs overlay).
# ============================================================================
set -euo pipefail

umask 077
ulimit -c 0 || true
swapoff -a 2>/dev/null || true

RUN_DIR="/run/onionmint"
MNT_CFG="/run/onionmint-cfg-mnt"
mkdir -p "$RUN_DIR" "$MNT_CFG"
chmod 700 "$RUN_DIR"

# Defaults (privacy-first: strict LAN-only, SSH disabled, lid-close ignored)
WIFI_SSID=""
WIFI_PASS=""
ONIONMINT_ACCOUNT_KEY=""
ONIONMINT_POOL_MODE="lan_only"
ONIONMINT_EXEC_MODE="pipeline"
ONIONMINT_TENSOR_WORKERS=""
ONIONMINT_TENSOR_MODEL="qwen3_30b_a3b_q40"
ONIONMINT_TENSOR_PORT="9999"
ONIONMINT_TENSOR_API_PORT="9990"
ONIONMINT_ENGRAM_MODEL_DIR=""
ONIONMINT_ROOM_CODE=""
ONIONMINT_COORDINATOR_URL="https://onionmint.com"
ONIONMINT_LAN_ONLY="1"
ONIONMINT_USE_TOR="0"
ONIONMINT_LID_IGNORE="1"
ONIONMINT_MAX_RAM_PCT="90"
ONIONMINT_DEVICE_NAME=""
ENABLE_SSH="0"
SSH_PUBKEY=""
CONFIG_SOURCE="none (default standby)"

# Safe allowlisted config parser — NEVER `source`s untrusted USB files!
parse_onionmint_conf() {
    local conf_file="$1"
    local line key val
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        [[ "$line" =~ ^[[:space:]]*$ ]] && continue
        if [[ "$line" =~ ^[[:space:]]*([A-Z0-9_]+)[[:space:]]*=(.*)$ ]]; then
            key="${BASH_REMATCH[1]}"
            val="${BASH_REMATCH[2]}"
            # Strip surrounding whitespace and matching quotes
            val="$(printf '%s' "$val" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
            if [[ "$val" =~ ^\"(.*)\"$ ]]; then
                val="${BASH_REMATCH[1]}"
            elif [[ "$val" =~ ^\'(.*)\'$ ]]; then
                val="${BASH_REMATCH[1]}"
            fi
            case "$key" in
                WIFI_SSID) WIFI_SSID="$val" ;;
                WIFI_PASS) WIFI_PASS="$val" ;;
                ONIONMINT_ACCOUNT_KEY) ONIONMINT_ACCOUNT_KEY="$val" ;;
                ONIONMINT_POOL_MODE)
                    case "$val" in
                        lan_only|room|public) ONIONMINT_POOL_MODE="$val" ;;
                    esac
                    ;;
                ONIONMINT_EXEC_MODE)
                    case "$val" in
                        pipeline|tensor_worker|tensor_root|engram_n100) ONIONMINT_EXEC_MODE="$val" ;;
                    esac
                    ;;
                ONIONMINT_ENGRAM_MODEL_DIR)
                    if [[ "$val" =~ ^[A-Za-z0-9._/-]*$ ]]; then
                        ONIONMINT_ENGRAM_MODEL_DIR="$val"
                    fi
                    ;;
                ONIONMINT_TENSOR_WORKERS)
                    if [[ "$val" =~ ^[0-9.:[:space:]]*$ ]]; then
                        ONIONMINT_TENSOR_WORKERS="$val"
                    fi
                    ;;
                ONIONMINT_TENSOR_MODEL)
                    if [[ "$val" =~ ^[A-Za-z0-9._/-]*$ ]]; then
                        ONIONMINT_TENSOR_MODEL="$val"
                    fi
                    ;;
                ONIONMINT_TENSOR_PORT)
                    if [[ "$val" =~ ^[0-9]{4,5}$ ]] && [ "$val" -ge 1024 ] && [ "$val" -le 65535 ]; then
                        ONIONMINT_TENSOR_PORT="$val"
                    fi
                    ;;
                ONIONMINT_TENSOR_API_PORT)
                    if [[ "$val" =~ ^[0-9]{4,5}$ ]] && [ "$val" -ge 1024 ] && [ "$val" -le 65535 ]; then
                        ONIONMINT_TENSOR_API_PORT="$val"
                    fi
                    ;;
                ONIONMINT_ROOM_CODE) ONIONMINT_ROOM_CODE="$val" ;;
                ONIONMINT_COORDINATOR_URL)
                    if [[ "$val" =~ ^https?://[A-Za-z0-9.:/_-]+$ ]]; then
                        ONIONMINT_COORDINATOR_URL="$val"
                    fi
                    ;;
                ONIONMINT_LAN_ONLY) [[ "$val" == "0" || "$val" == "1" ]] && ONIONMINT_LAN_ONLY="$val" ;;
                ONIONMINT_USE_TOR) [[ "$val" == "0" || "$val" == "1" ]] && ONIONMINT_USE_TOR="$val" ;;
                ONIONMINT_LID_IGNORE) [[ "$val" == "0" || "$val" == "1" ]] && ONIONMINT_LID_IGNORE="$val" ;;
                ONIONMINT_MAX_RAM_PCT)
                    if [[ "$val" =~ ^[0-9]{2}$ ]] && [ "$val" -ge 50 ] && [ "$val" -le 95 ]; then
                        ONIONMINT_MAX_RAM_PCT="$val"
                    fi
                    ;;
                ONIONMINT_DEVICE_NAME) ONIONMINT_DEVICE_NAME="${val:0:48}" ;;
                ENABLE_SSH) [[ "$val" == "0" || "$val" == "1" ]] && ENABLE_SSH="$val" ;;
                SSH_PUBKEY) SSH_PUBKEY="$val" ;;
            esac
        fi
    done < "$conf_file"
}

has_active_conf() {
    local conf_file="$1"
    [ -f "$conf_file" ] && grep -qE '^[[:space:]]*[A-Z0-9_]+[[:space:]]*=' "$conf_file" 2>/dev/null
}

load_usb_config() {
    # 1. Probe external FAT32/exFAT/ext4 USB partitions first (allows external override)
    local dev
    for dev in $(lsblk -pnro NAME,FSTYPE 2>/dev/null | awk '$2 ~ /^(vfat|exfat|ext4)$/ {print $1}'); do
        if mount -o ro,nosuid,nodev,noexec "$dev" "$MNT_CFG" 2>/dev/null; then
            if has_active_conf "$MNT_CFG/onionmint.conf"; then
                parse_onionmint_conf "$MNT_CFG/onionmint.conf"
                CONFIG_SOURCE="$dev:/onionmint.conf (unmounted after RAM load)"
                umount "$MNT_CFG" 2>/dev/null || true
                return 0
            fi
            umount "$MNT_CFG" 2>/dev/null || true
        fi
    done

    # 2. Check embedded pre-configured slot on the mounted live boot medium
    for candidate in /run/live/medium/onionmint.conf /lib/live/mount/medium/onionmint.conf /boot/onionmint.conf; do
        if has_active_conf "$candidate"; then
            parse_onionmint_conf "$candidate"
            CONFIG_SOURCE="$candidate (embedded ISO config, RAM-loaded)"
            return 0
        fi
    done

    # 3. Fallback for `toram` boot mode: briefly mount iso9660 boot device to read embedded slot, then unmount
    for dev in $(lsblk -pnro NAME,FSTYPE 2>/dev/null | awk '$2 == "iso9660" {print $1}'); do
        if mount -o ro,nosuid,nodev,noexec "$dev" "$MNT_CFG" 2>/dev/null; then
            if has_active_conf "$MNT_CFG/onionmint.conf"; then
                parse_onionmint_conf "$MNT_CFG/onionmint.conf"
                CONFIG_SOURCE="$dev:/onionmint.conf (embedded ISO toram, unmounted)"
                umount "$MNT_CFG" 2>/dev/null || true
                return 0
            fi
            umount "$MNT_CFG" 2>/dev/null || true
        fi
    done
    return 0
}

apply_privacy_firewall() {
    if ! command -v nft >/dev/null 2>&1; then
        echo "[onionmint-os] WARN: nftables not available"
        return 0
    fi

    local ssh_rule=""
    if [ "$ENABLE_SSH" = "1" ] && [ -n "$SSH_PUBKEY" ]; then
        ssh_rule="ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } tcp dport 22 accept"
    fi

    local output_block=""
    if [ "$ONIONMINT_LAN_ONLY" = "1" ] || [ "$ONIONMINT_POOL_MODE" = "lan_only" ]; then
        output_block="
        policy drop;
        oif \"lo\" accept
        ct state established,related accept
        udp dport { 67, 68 } accept
        ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } accept
        "
    else
        output_block="
        policy accept;
        "
    fi

    nft -f - <<EOF
flush ruleset
table inet onionmint_privacy {
    chain input {
        type filter hook input priority 0; policy drop;
        iif "lo" accept
        ct state established,related accept
        ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } tcp dport { 11490, 50052, 9990, 9999 } accept
        ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } udp dport 11491 accept
        ${ssh_rule}
    }
    chain forward {
        type filter hook forward priority 0; policy drop;
    }
    chain output {
        type filter hook output priority 0;
        ${output_block}
    }
}
EOF
}

configure_power_and_display() {
    if [ "$ONIONMINT_LID_IGNORE" = "1" ]; then
        # Blank console after 1 minute & dim backlight so closed-lid stacks stay cool
        setterm --blank 1 >/dev/tty1 2>/dev/null || true
        for bl in /sys/class/backlight/*/brightness; do
            [ -w "$bl" ] && echo 0 > "$bl" 2>/dev/null || true
        done
    fi
    # Set CPU scaling governor to performance when plugged into AC
    for gov in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
        [ -w "$gov" ] && echo performance > "$gov" 2>/dev/null || true
    done
}

configure_network() {
    # Bring up Ethernet interfaces first
    local iface
    for iface in /sys/class/net/*; do
        iface="$(basename "$iface")"
        [ "$iface" = "lo" ] && continue
        ip link set "$iface" up 2>/dev/null || true
        if [ ! -d "/sys/class/net/$iface/wireless" ]; then
            dhclient -nw "$iface" 2>/dev/null || true
        fi
    done

    # Connect Wi-Fi if configured in onionmint.conf (written strictly to tmpfs 0600)
    if [ -n "$WIFI_SSID" ]; then
        local wifi_if=""
        for iface in /sys/class/net/*; do
            if [ -d "$iface/wireless" ]; then
                wifi_if="$(basename "$iface")"
                break
            fi
        done
        if [ -n "$wifi_if" ] && command -v wpa_supplicant >/dev/null 2>&1; then
            local wpa_cfg="$RUN_DIR/wpa.conf"
            if [ -n "$WIFI_PASS" ]; then
                wpa_passphrase "$WIFI_SSID" "$WIFI_PASS" > "$wpa_cfg"
            else
                printf 'network={\n  ssid="%s"\n  key_mgmt=NONE\n}\n' "$WIFI_SSID" > "$wpa_cfg"
            fi
            chmod 600 "$wpa_cfg"
            ip link set "$wifi_if" up 2>/dev/null || true
            wpa_supplicant -B -i "$wifi_if" -c "$wpa_cfg" >/dev/null 2>&1 || true
            dhclient -nw "$wifi_if" 2>/dev/null || true
        fi
    fi

    # Wait briefly for a LAN IP
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if ip -4 -o addr show scope global | grep -q 'inet '; then
            break
        fi
        sleep 1
    done
}

configure_optional_ssh() {
    if [ "$ENABLE_SSH" = "1" ] && [ -n "$SSH_PUBKEY" ]; then
        mkdir -p /root/.ssh
        chmod 700 /root/.ssh
        printf '%s\n' "$SSH_PUBKEY" > /root/.ssh/authorized_keys
        chmod 600 /root/.ssh/authorized_keys
        systemctl start ssh 2>/dev/null || true
    else
        systemctl stop ssh 2>/dev/null || true
        systemctl disable ssh 2>/dev/null || true
    fi
}

print_status_banner() {
    local total_mb avail_mb lan_ip fw_label
    total_mb="$(awk '/MemTotal:/ {printf "%d", $2/1024}' /proc/meminfo)"
    avail_mb="$(awk '/MemAvailable:/ {printf "%d", $2/1024}' /proc/meminfo)"
    lan_ip="$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | head -n1)"
    [ -z "$lan_ip" ] && lan_ip="(waiting for DHCP)"
    if [ "$ONIONMINT_LAN_ONLY" = "1" ] || [ "$ONIONMINT_POOL_MODE" = "lan_only" ]; then
        fw_label="STRICT LAN-ONLY (WAN blocked)"
    elif [ "$ONIONMINT_USE_TOR" = "1" ]; then
        fw_label="TOR SOCKS5 + LAN Firewall"
    else
        fw_label="LAN Inbound + HTTPS Hub"
    fi

    local isa_label="SSE4.2 (universal Celeron-safe)"
    if grep -qw avx2 /proc/cpuinfo 2>/dev/null && grep -qw fma /proc/cpuinfo 2>/dev/null && grep -qw f16c /proc/cpuinfo 2>/dev/null && grep -qw bmi2 /proc/cpuinfo 2>/dev/null; then
        isa_label="AVX2+FMA+F16C (auto-dispatched)"
    fi

    cat <<EOF
========================================================================
  OnionMint OS v0.3.4 — Headless Amnesic AI Compute Appliance (RAM-Only)
========================================================================
  Hardware RAM : ${avail_mb} MB available / ${total_mb} MB total (Swap: OFF)
  CPU ISA      : ${isa_label}
  LAN Address  : ${lan_ip}
  RPC Backend  : $([ "${RPC_LIVE:-0}" = "1" ] && echo "llama.cpp rpc-server LIVE on ${lan_ip%%/*}:50052 (LAN-only)" || echo "standby (see /run/onionmint/rpc-server.log)")
  Pool / Engine: ${ONIONMINT_POOL_MODE} / ${ONIONMINT_EXEC_MODE}
  Firewall     : ${fw_label}
  Lid Policy   : $([ "$ONIONMINT_LID_IGNORE" = "1" ] && echo "CLOSED-LID BLADE MODE (ignore sleep)" || echo "Standard")
  Config Source: ${CONFIG_SOURCE}
  Storage      : Read-only SquashFS + 75% RAM tmpfs model cache (unplug = zero trace)
========================================================================
EOF
}

main() {
    load_usb_config
    configure_power_and_display
    configure_optional_ssh
    configure_network
    apply_privacy_firewall

    if [ "$ONIONMINT_USE_TOR" = "1" ] && [ "$ONIONMINT_LAN_ONLY" != "1" ]; then
        systemctl start tor 2>/dev/null || true
        export ONIONMINT_TOR_SOCKS5="127.0.0.1:9050"
    fi

    # Start native C++ llama.cpp rpc-server in the background (strictly RFC1918 LAN-only via nftables :50052)
    # Allows Desktop/Laptop GPUs to pool this machine's bare-metal RAM via `llama-server --rpc <LAN-IP>:50052`
    RPC_LIVE="0"
    if [ -x /usr/local/bin/rpc-server ]; then
        HOME="$RUN_DIR" XDG_CACHE_HOME="$RUN_DIR" \
            /usr/local/bin/rpc-server --host 0.0.0.0 --port 50052 >/run/onionmint/rpc-server.log 2>&1 &
        for _ in 1 2 3 4 5 6; do
            if grep -qi ':C384 ' /proc/net/tcp /proc/net/tcp6 2>/dev/null; then
                RPC_LIVE="1"
                break
            fi
            sleep 0.3
        done
    fi

    print_status_banner

    # Pick fastest CPU-safe distributed-llama binary (AVX2 when available, SSE4.2 on Celeron N4020)
    local dllama_bin="/usr/local/bin/dllama-sse42"
    local dllama_api_bin="/usr/local/bin/dllama-api-sse42"
    if grep -qw avx2 /proc/cpuinfo 2>/dev/null && [ -x /usr/local/bin/dllama-avx2 ]; then
        dllama_bin="/usr/local/bin/dllama-avx2"
        dllama_api_bin="/usr/local/bin/dllama-api-avx2"
    fi
    local nthreads
    nthreads="$(nproc 2>/dev/null || echo 2)"

    # Mode 1: Megatron-LM Tensor Parallel Worker (zero local model files, RAM-only slice over Ethernet!)
    if [ "$ONIONMINT_EXEC_MODE" = "tensor_worker" ] && [ -x "$dllama_bin" ]; then
        echo "[onionmint-os] Starting Tensor Parallel worker ($dllama_bin) on 0.0.0.0:${ONIONMINT_TENSOR_PORT} (${nthreads} threads)..."
        exec "$dllama_bin" worker --host 0.0.0.0 --port "$ONIONMINT_TENSOR_PORT" --nthreads "$nthreads"
    fi

    # Mode 2: Megatron-LM Tensor Parallel Root API (coordinates 2/4/8/16 power-of-two nodes over LAN)
    if [ "$ONIONMINT_EXEC_MODE" = "tensor_root" ] && [ -x "$dllama_api_bin" ]; then
        local model_dir="/run/onionmint/tensor-models"
        mkdir -p "$model_dir"
        local m_file="$model_dir/${ONIONMINT_TENSOR_MODEL}.m"
        local t_file="$model_dir/${ONIONMINT_TENSOR_MODEL}.t"
        if [ -f "$m_file" ] && [ -f "$t_file" ]; then
            local tp_args=(
                "--host" "0.0.0.0"
                "--port" "$ONIONMINT_TENSOR_API_PORT"
                "--model" "$m_file"
                "--tokenizer" "$t_file"
                "--buffer-float-type" "q80"
                "--nthreads" "$nthreads"
                "--max-seq-len" "4096"
            )
            if [ -n "$ONIONMINT_TENSOR_WORKERS" ]; then
                # shellcheck disable=SC2206
                local w_arr=($ONIONMINT_TENSOR_WORKERS)
                tp_args+=("--workers" "${w_arr[@]}")
            fi
            echo "[onionmint-os] Starting Tensor Parallel Root API on port ${ONIONMINT_TENSOR_API_PORT}..."
            exec "$dllama_api_bin" "${tp_args[@]}"
        else
            echo "[onionmint-os] Tensor Root ready (place ${ONIONMINT_TENSOR_MODEL}.m and .t in $model_dir or run /opt/onionmint-os/dllama/launch.py)."
        fi
    fi

    # Mode 2B: Dynamic Engram Edge CPU Engine (Apache-2.0, AVX-VNNI --native mode for Intel N100 / 12th-gen+ / Zen 5)
    if [ "$ONIONMINT_EXEC_MODE" = "engram_n100" ]; then
        export PYTHONPATH="/opt/onionmint-os"
        local engram_dir="$ONIONMINT_ENGRAM_MODEL_DIR"
        if [ -z "$engram_dir" ]; then
            local mnt_eng="/run/onionmint/engram-nvme"
            mkdir -p "$mnt_eng"
            local edev
            for edev in $(lsblk -pnro NAME,FSTYPE 2>/dev/null | awk '$2 ~ /^(ext4|exfat|vfat|btrfs|xfs)$/ {print $1}'); do
                if mount -o ro,nosuid,nodev,noexec "$edev" "$mnt_eng" 2>/dev/null; then
                    if find "$mnt_eng" -maxdepth 3 -iname '*Qwen4*35B*.gguf' 2>/dev/null | grep -q .; then
                        engram_dir="$mnt_eng"
                        break
                    fi
                    umount "$mnt_eng" 2>/dev/null || true
                fi
            done
        fi
        echo "[onionmint-os] Starting Dynamic Engram Edge CPU OpenAI adapter (--native, port 11490, model_dir=${engram_dir:-none})..."
        local eng_args=("-m" "onionmint.worker.engram_backend" "--host" "0.0.0.0" "--port" "11490" "--threads" "$nthreads")
        if [ -n "$engram_dir" ]; then
            eng_args+=("--model-dir" "$engram_dir")
        fi
        exec python3 "${eng_args[@]}"
    fi

    # Mode 3 (Default): OnionMint Pipeline Layer-Slicing worker (Friend Rooms / Public Pool / LAN Coordinator)
    local worker_py="/opt/onionmint-os/onionmint/worker/pipeline_stage.py"
    local is_lan_coord="0"
    if [[ "$ONIONMINT_COORDINATOR_URL" =~ ^https?://(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[0-1])\.|127\.|localhost) ]]; then
        is_lan_coord="1"
    fi

    # If strict air-gapped LAN-only is enabled with no local LAN coordinator, run LAN Tensor worker + health discovery
    if { [ "$ONIONMINT_LAN_ONLY" = "1" ] || [ "$ONIONMINT_POOL_MODE" = "lan_only" ]; } && [ "$is_lan_coord" != "1" ]; then
        if [ -x "$dllama_bin" ]; then
            echo "[onionmint-os] Air-gapped LAN-only mode: starting Tensor Parallel worker ($dllama_bin) on LAN port ${ONIONMINT_TENSOR_PORT} (${nthreads} threads)..."
            "$dllama_bin" worker --host 0.0.0.0 --port "$ONIONMINT_TENSOR_PORT" --nthreads "$nthreads" >/run/onionmint/dllama-worker.log 2>&1 &
        fi
        echo "[onionmint-os] LAN-only ready! WAN outbound is blocked by nftables. (To join onionmint.com Friend Room or Public Pool, set Pool Mode = room or public.)"
        exec python3 -c '
import http.server, json, os, socket
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            mem = {}
            with open("/proc/meminfo") as f:
                for ln in f:
                    k, v = ln.split(":", 1)
                    mem[k.strip()] = int(v.strip().split()[0]) // 1024
            body = json.dumps({
                "status": "ready_lan_only",
                "service": "onionmint-os",
                "hostname": socket.gethostname(),
                "ram_total_mb": mem.get("MemTotal", 0),
                "ram_available_mb": mem.get("MemAvailable", 0),
                "amnesic": True,
                "swap_enabled": False,
                "lan_only_firewall": True,
                "tensor_worker_port": int(os.environ.get("ONIONMINT_TENSOR_PORT", "9999")),
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)
    def log_message(self, *a):
        pass
http.server.ThreadingHTTPServer(("0.0.0.0", 11490), H).serve_forever()
'
    fi

    if [ -f "$worker_py" ] && [ -n "$ONIONMINT_ACCOUNT_KEY" ]; then
        export PYTHONPATH="/opt/onionmint-os"
        export ONIONMINT_ALLOW_CPU_LLAMA_SERVER="1"
        # Mount a dedicated 75%-RAM volatile tmpfs for model weights (/run defaults to only 10% RAM on Debian)
        local model_tmpfs="/var/cache/onionmint-models"
        mkdir -p "$model_tmpfs"
        if ! mountpoint -q "$model_tmpfs" 2>/dev/null; then
            mount -t tmpfs -o size=75%,mode=0700 tmpfs "$model_tmpfs" 2>/dev/null || true
        fi
        local args=(
            "-u" "$worker_py"
            "--url" "$ONIONMINT_COORDINATOR_URL"
            "--wallet" "$ONIONMINT_ACCOUNT_KEY"
            "--model-id" "auto"
            "--device" "auto"
            "--quant" "auto"
            "--auto-pilot"
            "--standby-idle"
            "--no-gamer-auto-pause"
            "--primary-port" "11490"
            "--cache-dir" "$model_tmpfs"
            "--min-free-gb" "0.5"
        )
        if [ "$ONIONMINT_POOL_MODE" = "room" ] && [ -n "$ONIONMINT_ROOM_CODE" ]; then
            args+=("--room-code" "$ONIONMINT_ROOM_CODE")
        fi
        if [ "$ONIONMINT_USE_TOR" = "1" ]; then
            args+=("--tor-socks5" "127.0.0.1:9050")
        fi
        if [ -n "$ONIONMINT_DEVICE_NAME" ]; then
            args+=("--name" "$ONIONMINT_DEVICE_NAME")
        fi
        exec python3 "${args[@]}"
    fi

    echo "[onionmint-os] Standby: place onionmint.conf on your USB drive (generate at https://onionmint.com/os) and reboot."
    # Keep lightweight local health server alive on LAN port 11490 for cluster discovery
    exec python3 -c '
import http.server, json, os, socket
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            mem = {}
            with open("/proc/meminfo") as f:
                for ln in f:
                    k, v = ln.split(":", 1)
                    mem[k.strip()] = int(v.strip().split()[0]) // 1024
            body = json.dumps({
                "status": "standby",
                "service": "onionmint-os",
                "hostname": socket.gethostname(),
                "ram_total_mb": mem.get("MemTotal", 0),
                "ram_available_mb": mem.get("MemAvailable", 0),
                "amnesic": True,
                "swap_enabled": False,
                "needs_config": True,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)
    def log_message(self, *a):
        pass
http.server.ThreadingHTTPServer(("0.0.0.0", 11490), H).serve_forever()
'
}

main "$@"
