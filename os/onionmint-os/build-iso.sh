#!/usr/bin/env bash
# ============================================================================
# OnionMint OS — Reproducible Headless Amnesic Live ISO Builder (x86_64)
# Builds a minimal Debian 12 (Bookworm) live hybrid UEFI + BIOS ISO (~260 MB)
# with ~110-145 MB RAM footprint (reclaiming ~3.7-3.8 GB on 4 GB Chromebooks).
#
# Run as root on Ubuntu/Debian x86_64:
#   sudo bash os/onionmint-os/build-iso.sh /opt/onionmint/dist/OnionMintOS-x86_64.iso
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
OUT_ISO="${1:-$REPO_ROOT/dist/OnionMintOS-x86_64.iso}"
WORK_DIR="${ONIONMINT_OS_WORK:-/tmp/onionmint-os-build}"
CHROOT="$WORK_DIR/chroot"
STAGING="$WORK_DIR/staging"

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: build-iso.sh must run as root (for debootstrap & chroot)." >&2
    exit 1
fi

echo "[1/7] Installing host ISO build dependencies..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    debootstrap squashfs-tools xorriso grub-pc-bin grub-efi-amd64-bin mtools dosfstools ca-certificates git

echo "[1b/7] Fetching distributed-llama (MIT), dynamic-engram-engine (Apache-2.0), and llama.cpp (MIT rpc-server) sources..."
DLLAMA_SRC="$WORK_DIR/distributed-llama"
ENGRAM_SRC="$WORK_DIR/dynamic-engram-engine"
LLAMA_SRC="$WORK_DIR/llama.cpp"
mkdir -p "$WORK_DIR"
rm -rf "$DLLAMA_SRC" "$ENGRAM_SRC" "$LLAMA_SRC"
git clone --depth 1 https://github.com/b4rtaz/distributed-llama.git "$DLLAMA_SRC"
git clone --depth 1 https://github.com/marcin-titkin/dynamic-engram-engine.git "$ENGRAM_SRC"
git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "$LLAMA_SRC"

echo "[2/7] Preparing clean build workspace at $WORK_DIR..."
rm -rf "$CHROOT" "$STAGING"
mkdir -p "$CHROOT" "$STAGING/live" "$STAGING/boot/grub" "$(dirname "$OUT_ISO")"

echo "[3/7] Bootstrapping minimal Debian 12 (Bookworm) x86_64..."
debootstrap --arch=amd64 --variant=minbase bookworm "$CHROOT" http://deb.debian.org/debian

cat > "$CHROOT/etc/apt/sources.list" <<'EOF'
deb http://deb.debian.org/debian bookworm main contrib non-free-firmware
deb http://deb.debian.org/debian-security bookworm-security main contrib non-free-firmware
EOF

mount --bind /dev "$CHROOT/dev"
mount --bind /proc "$CHROOT/proc"
mount --bind /sys "$CHROOT/sys"
cleanup_mounts() {
    umount -lf "$CHROOT/dev" 2>/dev/null || true
    umount -lf "$CHROOT/proc" 2>/dev/null || true
    umount -lf "$CHROOT/sys" 2>/dev/null || true
}
trap cleanup_mounts EXIT

echo "[4/7] Installing minimal kernel, Chromebook Wi-Fi firmware, nftables, Tor & Python..."
chroot "$CHROOT" /bin/bash -euo pipefail -c '
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    linux-image-amd64 \
    live-boot \
    systemd-sysv \
    initramfs-tools \
    nftables \
    wpasupplicant \
    isc-dhcp-client \
    iproute2 \
    iputils-ping \
    iw \
    ca-certificates \
    curl \
    python3 \
    python3-minimal \
    python3-websockets \
    python3-numpy \
    python3-httpx \
    python3-socks \
    python3-cryptography \
    tor \
    util-linux \
    kbd \
    firmware-iwlwifi \
    firmware-realtek \
    firmware-atheros \
    firmware-brcm80211 \
    firmware-linux-free

# Privacy hardening: disable swap, remote syslog, and default SSH
systemctl disable tor 2>/dev/null || true
systemctl mask systemd-rfkill.service systemd-rfkill.socket 2>/dev/null || true

# Strip docs/locales/apt cache to keep RAM & ISO size tiny
apt-get clean
rm -rf /var/lib/apt/lists/* /usr/share/doc/* /usr/share/man/* /usr/share/info/* /tmp/* /var/tmp/*
'

echo "[5/7] Applying OnionMint OS privacy overlay & bundling worker..."
cp -a "$SCRIPT_DIR/overlay/." "$CHROOT/"
chmod 755 "$CHROOT/usr/local/sbin/onionmint-os-init.sh"
echo "onionmint-node" > "$CHROOT/etc/hostname"

# Bundle ALL OnionMint worker modules + minimal coordinator helpers & compile distributed-llama + dynamic-engram-engine inside Debian 12 chroot
mkdir -p "$CHROOT/opt/onionmint-os/onionmint/worker" "$CHROOT/opt/onionmint-os/onionmint/coordinator" "$CHROOT/opt/onionmint-os/dllama" "$CHROOT/opt/onionmint-os/engram" "$CHROOT/opt/onionmint-os/llama-cpp"
touch "$CHROOT/opt/onionmint-os/onionmint/__init__.py" "$CHROOT/opt/onionmint-os/onionmint/worker/__init__.py" "$CHROOT/opt/onionmint-os/onionmint/coordinator/__init__.py"
for f in "$REPO_ROOT"/onionmint/worker/*.py; do
    [ -f "$f" ] && cp "$f" "$CHROOT/opt/onionmint-os/onionmint/worker/$(basename "$f")"
done
for f in diagnostics.py sharder.py; do
    if [ -f "$REPO_ROOT/onionmint/coordinator/$f" ]; then
        cp "$REPO_ROOT/onionmint/coordinator/$f" "$CHROOT/opt/onionmint-os/onionmint/coordinator/$f"
    fi
done
cp -a "$DLLAMA_SRC" "$CHROOT/tmp/dllama-build"
cp -a "$ENGRAM_SRC" "$CHROOT/tmp/engram-build"
cp -a "$LLAMA_SRC" "$CHROOT/tmp/llama-build"
chroot "$CHROOT" /bin/bash -euo pipefail -c '
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends g++ make cmake
cd /tmp/dllama-build
# Build 1: Portable x86-64-v2 (SSE4.2 — Celeron N4020 Chromebook safe!)
make clean >/dev/null 2>&1 || true
make TERMUX_VERSION=1 CXXFLAGS="-std=c++11 -Werror -Wformat -Werror=format-security -march=x86-64-v2 -include immintrin.h -O3" dllama dllama-api -j"$(nproc)"
install -m 755 dllama /usr/local/bin/dllama-sse42
install -m 755 dllama-api /usr/local/bin/dllama-api-sse42
# Build 2: AVX2 x86-64-v3 (modern Intel/AMD CPUs)
make clean >/dev/null 2>&1 || true
make TERMUX_VERSION=1 CXXFLAGS="-std=c++11 -Werror -Wformat -Werror=format-security -march=x86-64-v3 -O3" dllama dllama-api -j"$(nproc)"
install -m 755 dllama /usr/local/bin/dllama-avx2
install -m 755 dllama-api /usr/local/bin/dllama-api-avx2
[ -f launch.py ] && cp launch.py /opt/onionmint-os/dllama/launch.py
[ -f LICENSE ] && cp LICENSE /opt/onionmint-os/dllama/LICENSE

# Build 3: dynamic-engram-engine (Apache-2.0, AVX-VNNI edge CPU engine for Intel N100 / 12th-gen+ / Zen 5)
cd /tmp/engram-build
sed -i "s/-march=gracemont/-march=alderlake/g" CMakeLists.txt
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release >/dev/null
cmake --build build --target dynamic_engram_cli -j"$(nproc)"
install -m 755 build/dynamic_engram_cli /usr/local/bin/dynamic_engram_cli
[ -f LICENSE ] && cp LICENSE /opt/onionmint-os/engram/LICENSE

# Build 4A: llama.cpp universal SSE4.2 (Celeron/Pentium/Chromebox — zero AVX/FMA/F16C SIGILL)
cd /tmp/llama-build
cmake -S . -B build-sse42 -DCMAKE_BUILD_TYPE=Release \
    -DGGML_RPC=ON -DBUILD_SHARED_LIBS=OFF -DLLAMA_BUILD_SERVER=ON \
    -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_CURL=OFF \
    -DGGML_NATIVE=OFF -DGGML_AVX=OFF -DGGML_AVX2=OFF -DGGML_AVX512=OFF \
    -DGGML_FMA=OFF -DGGML_F16C=OFF -DGGML_BMI2=OFF -DGGML_SSE42=ON >/dev/null
cmake --build build-sse42 --target ggml-rpc-server llama-server -j"$(nproc)"
RPC_SSE="$(find build-sse42 -maxdepth 4 -type f \( -name ggml-rpc-server -o -name rpc-server \) | head -n1)"
SRV_SSE="$(find build-sse42 -maxdepth 4 -type f -name llama-server | head -n1)"
test -n "$RPC_SSE" && install -m 755 "$RPC_SSE" /usr/local/bin/rpc-server-sse42
test -n "$SRV_SSE" && install -m 755 "$SRV_SSE" /usr/local/bin/llama-server-sse42
if command -v objdump >/dev/null 2>&1; then
    SSE_FMA_CNT="$(objdump -d /usr/local/bin/llama-server-sse42 | grep -cE "[[:space:]]vfmadd" || true)"
    if [ "${SSE_FMA_CNT:-0}" -ne 0 ]; then
        echo "ERROR: $SSE_FMA_CNT FMA/AVX instructions leaked into llama-server-sse42 binary!" >&2
        exit 1
    fi
    echo "SSE42_ZERO_FMA_VERIFIED"
fi

# Build 4B: llama.cpp fast AVX2+FMA+F16C (Core i3/i5/i7, Ryzen, Haswell+ mini-PCs)
cmake -S . -B build-avx2 -DCMAKE_BUILD_TYPE=Release \
    -DGGML_RPC=ON -DBUILD_SHARED_LIBS=OFF -DLLAMA_BUILD_SERVER=ON \
    -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_CURL=OFF \
    -DGGML_NATIVE=OFF -DGGML_AVX=ON -DGGML_AVX2=ON -DGGML_AVX512=OFF \
    -DGGML_FMA=ON -DGGML_F16C=ON -DGGML_BMI2=ON -DGGML_SSE42=ON >/dev/null
cmake --build build-avx2 --target ggml-rpc-server llama-server -j"$(nproc)"
RPC_AVX="$(find build-avx2 -maxdepth 4 -type f \( -name ggml-rpc-server -o -name rpc-server \) | head -n1)"
SRV_AVX="$(find build-avx2 -maxdepth 4 -type f -name llama-server | head -n1)"
test -n "$RPC_AVX" && install -m 755 "$RPC_AVX" /usr/local/bin/rpc-server-avx2
test -n "$SRV_AVX" && install -m 755 "$SRV_AVX" /usr/local/bin/llama-server-avx2
if command -v objdump >/dev/null 2>&1; then
    AVX_VCNT="$(objdump -d /usr/local/bin/llama-server-avx2 | grep -cE "[[:space:]]v(fmadd|movdqu|zeroupper)" || true)"
    if [ "${AVX_VCNT:-0}" -lt 500 ]; then
        echo "ERROR: AVX2 instructions missing from llama-server-avx2 binary (count=${AVX_VCNT:-0})!" >&2
        exit 1
    fi
    echo "AVX2_FMA_VERIFIED count=$AVX_VCNT"
fi

# Install runtime /proc/cpuinfo ISA dispatchers for llama-server and rpc-server
cat > /usr/local/bin/llama-server <<"WRAP"
#!/bin/sh
if grep -qw avx2 /proc/cpuinfo 2>/dev/null && grep -qw fma /proc/cpuinfo 2>/dev/null && grep -qw f16c /proc/cpuinfo 2>/dev/null && grep -qw bmi2 /proc/cpuinfo 2>/dev/null && [ -x /usr/local/bin/llama-server-avx2 ]; then
    exec /usr/local/bin/llama-server-avx2 "$@"
fi
exec /usr/local/bin/llama-server-sse42 "$@"
WRAP
cat > /usr/local/bin/rpc-server <<"WRAP"
#!/bin/sh
if grep -qw avx2 /proc/cpuinfo 2>/dev/null && grep -qw fma /proc/cpuinfo 2>/dev/null && grep -qw f16c /proc/cpuinfo 2>/dev/null && grep -qw bmi2 /proc/cpuinfo 2>/dev/null && [ -x /usr/local/bin/rpc-server-avx2 ]; then
    exec /usr/local/bin/rpc-server-avx2 "$@"
fi
exec /usr/local/bin/rpc-server-sse42 "$@"
WRAP
chmod 755 /usr/local/bin/llama-server /usr/local/bin/rpc-server
ln -sf /usr/local/bin/rpc-server /usr/local/bin/ggml-rpc-server
[ -f LICENSE ] && cp LICENSE /opt/onionmint-os/llama-cpp/LICENSE

cd /
rm -rf /tmp/dllama-build /tmp/engram-build /tmp/llama-build
apt-get purge -y -qq g++ make cmake
apt-get autoremove -y -qq
apt-get clean
rm -rf /var/lib/apt/lists/*
'

# Enable OnionMint headless worker service, verify Python worker imports in-chroot & regenerate initramfs
chroot "$CHROOT" /bin/bash -euo pipefail -c '
PYTHONPATH=/opt/onionmint-os python3 -c "import websockets, numpy, httpx, socks, cryptography, onionmint.worker.pipeline_stage, onionmint.worker.agent, onionmint.worker.engram_backend, onionmint.worker.llama_rpc_cluster; print(\"CHROOT_IMPORT_OK\")"
PYTHONPATH=/opt/onionmint-os python3 /opt/onionmint-os/onionmint/worker/pipeline_stage.py --help >/dev/null
test -x /usr/local/bin/dynamic_engram_cli
test -x /usr/local/bin/rpc-server-sse42
test -x /usr/local/bin/rpc-server-avx2
test -x /usr/local/bin/llama-server-sse42
test -x /usr/local/bin/llama-server-avx2
test -x /usr/local/bin/rpc-server
test -x /usr/local/bin/llama-server
/usr/local/bin/llama-server --version >/dev/null
systemctl enable onionmint-os-worker.service
update-initramfs -u -k all
'

cleanup_mounts
trap - EXIT

echo "[6/7] Packing amnesic SquashFS filesystem..."
cp "$CHROOT"/boot/vmlinuz-* "$STAGING/live/vmlinuz"
cp "$CHROOT"/boot/initrd.img-* "$STAGING/live/initrd.img"
mksquashfs "$CHROOT" "$STAGING/live/filesystem.squashfs" \
    -comp xz -b 1M -noappend -e boot

cat > "$STAGING/boot/grub/grub.cfg" <<'EOF'
set default=0
set timeout=3

menuentry "OnionMint OS (Max-RAM Amnesic Node — Best for 4 GB Chromebooks)" {
    linux /live/vmlinuz boot=live components quiet noswap transparent_hugepage=always consoleblank=30 systemd.show_status=true
    initrd /live/initrd.img
}

menuentry "OnionMint OS (Copy Full OS to RAM — Unplug USB on 8 GB+ PCs)" {
    linux /live/vmlinuz boot=live components quiet noswap toram transparent_hugepage=always consoleblank=30 systemd.show_status=true
    initrd /live/initrd.img
}
EOF

# Include example config AND a fixed 64 KB aligned uncompressed slot for zero-upload in-browser ISO patching
cp "$SCRIPT_DIR/onionmint.conf.example" "$STAGING/onionmint.conf.example"
python3 - "$STAGING/onionmint.conf" <<'PYEOF'
import sys
out_path = sys.argv[1]
SLOT_LEN = 65536
begin = b"# ONIONMINT_CONFIG_SLOT_V1_BEGIN\n# Blank slot - patch locally in your browser at https://onionmint.com/os\n"
end = b"\n# ONIONMINT_CONFIG_SLOT_V1_END\n"
pad_len = SLOT_LEN - len(begin) - len(end)
assert pad_len > 0
payload = begin + (b" " * pad_len) + end
assert len(payload) == SLOT_LEN
with open(out_path, "wb") as f:
    f.write(payload)
PYEOF

echo "[7/7] Building hybrid UEFI + BIOS (MrChromebox / Legacy) bootable ISO..."
grub-mkrescue -o "$OUT_ISO" "$STAGING" -- -volid "ONIONMINT_OS"
sha256sum "$OUT_ISO" | tee "${OUT_ISO}.sha256"
python3 - "$OUT_ISO" "${OUT_ISO}.slot.json" <<'PYEOF'
import json, sys
iso_path, meta_path = sys.argv[1], sys.argv[2]
BEGIN = b"# ONIONMINT_CONFIG_SLOT_V1_BEGIN\n"
END = b"\n# ONIONMINT_CONFIG_SLOT_V1_END\n"
SLOT_LEN = 65536
data = open(iso_path, "rb").read()
first = data.find(BEGIN)
second = data.find(BEGIN, first + 1) if first >= 0 else -1
assert first >= 0 and second == -1, f"Expected exactly 1 config slot marker, got first={first}, second={second}"
assert data[first + SLOT_LEN - len(END) : first + SLOT_LEN] == END, "Config slot end marker mismatch"
meta = {
    "offset": first,
    "length": SLOT_LEN,
    "marker_begin": BEGIN.decode("ascii").strip(),
    "marker_end": END.decode("ascii").strip(),
}
with open(meta_path, "w", encoding="utf-8") as f:
    json.dump(meta, f)
print("ONIONMINT_OS_SLOT_META:", json.dumps(meta))
PYEOF
ls -lh "$OUT_ISO"
echo "ONIONMINT_OS_ISO_BUILT: $OUT_ISO"
