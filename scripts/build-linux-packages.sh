#!/usr/bin/env bash
# Build Linux .deb package (with systemd --user unit) and AppImage scaffold
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST_DIR="${ROOT_DIR}/dist"
VERSION="${ONIONMINT_VERSION:-0.6.1}"
ARCH="amd64"
DEB_NAME="onionmint-worker_${VERSION}_${ARCH}.deb"
DEB_PATH="${DIST_DIR}/${DEB_NAME}"
DEB_ROOT="$(mktemp -d "/tmp/onionmint-deb-stage-${VERSION}.XXXXXX")"
chmod 0755 "${DEB_ROOT}"
APPDIR="${DIST_DIR}/OnionMint.AppDir"
APPIMAGE_PATH="${DIST_DIR}/OnionMint-x86_64.AppImage"

cleanup_deb_stage() {
  rm -rf "${DEB_ROOT}"
}
trap cleanup_deb_stage EXIT

mkdir -p "${DIST_DIR}"
rm -rf "${APPDIR}"

echo "[1/4] Staging Debian package tree at ${DEB_ROOT}..."
mkdir -p "${DEB_ROOT}/DEBIAN" \
         "${DEB_ROOT}/opt/onionmint-worker/onionmint/worker" \
         "${DEB_ROOT}/usr/local/bin" \
         "${DEB_ROOT}/usr/lib/systemd/user"

if [[ -f "${ROOT_DIR}/onionmint/__init__.py" ]]; then
  cp "${ROOT_DIR}/onionmint/__init__.py" "${DEB_ROOT}/opt/onionmint-worker/onionmint/__init__.py"
else
  touch "${DEB_ROOT}/opt/onionmint-worker/onionmint/__init__.py"
fi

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

for wf in "${WORKER_MODULES[@]}"; do
  cp "${ROOT_DIR}/onionmint/worker/${wf}" "${DEB_ROOT}/opt/onionmint-worker/onionmint/worker/${wf}"
done
cp "${ROOT_DIR}/requirements.txt" "${DEB_ROOT}/opt/onionmint-worker/requirements.txt"

cat >"${DEB_ROOT}/usr/local/bin/onionmint-worker" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
APP_HOME="/opt/onionmint-worker"
VENV_DIR="${HOME}/.onionmint-worker/venv"
mkdir -p "${HOME}/.onionmint-worker"
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  python3 -m venv "${VENV_DIR}"
  "${VENV_DIR}/bin/pip" install --quiet --upgrade pip
  "${VENV_DIR}/bin/pip" install --quiet -r "${APP_HOME}/requirements.txt" numpy torch transformers safetensors huggingface_hub websockets
fi
export PYTHONPATH="${APP_HOME}:${PYTHONPATH:-}"
exec "${VENV_DIR}/bin/python" -m onionmint.worker.pipeline_stage "$@"
EOF
chmod 0755 "${DEB_ROOT}/usr/local/bin/onionmint-worker"

cat >"${DEB_ROOT}/usr/lib/systemd/user/onionmint-worker.service" <<'EOF'
[Unit]
Description=OnionMint Distributed AI Pipeline Stage Worker
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=-%h/.config/onionmint/worker.env
ExecStart=/usr/local/bin/onionmint-worker --auto-slice
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
chmod 0644 "${DEB_ROOT}/usr/lib/systemd/user/onionmint-worker.service"

cat >"${DEB_ROOT}/DEBIAN/control" <<EOF
Package: onionmint-worker
Version: ${VERSION}
Section: net
Priority: optional
Architecture: ${ARCH}
Maintainer: OnionMint <ops@onionmint.com>
Depends: python3 (>= 3.10), python3-venv, systemd
Description: OnionMint Smart-Idle & Distributed AI Pipeline Worker
 Contributes idle GPU VRAM or CPU RAM to 3-hop onion-encrypted
 open-weight LLM and diffusion pipelines.
EOF

cat >"${DEB_ROOT}/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
echo "OnionMint Worker installed. Configure ~/.config/onionmint/worker.env and run:"
echo "  systemctl --user daemon-reload && systemctl --user enable --now onionmint-worker.service"
EOF
chmod 0755 "${DEB_ROOT}/DEBIAN/postinst"

cat >"${DEB_ROOT}/DEBIAN/prerm" <<'EOF'
#!/usr/bin/env bash
set -e
if command -v systemctl >/dev/null 2>&1; then
  systemctl --user stop onionmint-worker.service >/dev/null 2>&1 || true
fi
EOF
chmod 0755 "${DEB_ROOT}/DEBIAN/prerm"

chmod 0755 "${DEB_ROOT}/DEBIAN" "${DEB_ROOT}/DEBIAN/postinst" "${DEB_ROOT}/DEBIAN/prerm"

if command -v dpkg-deb >/dev/null 2>&1; then
  echo "[2/4] Building ${DEB_PATH} with dpkg-deb..."
  dpkg-deb --build --root-owner-group "${DEB_ROOT}" "${DEB_PATH}"
else
  echo "WARNING: dpkg-deb not installed; skipping .deb archive creation (staging tree at ${DEB_ROOT})." >&2
fi

echo "[3/4] Creating AppImage AppDir scaffold at ${APPDIR}..."
mkdir -p "${APPDIR}/usr/bin" "${APPDIR}/usr/share/onionmint/onionmint/worker"
cp -R "${DEB_ROOT}/opt/onionmint-worker/onionmint" "${APPDIR}/usr/share/onionmint/"
cp "${ROOT_DIR}/requirements.txt" "${APPDIR}/usr/share/onionmint/requirements.txt"
if [[ -f "${ROOT_DIR}/onionmint/web/onionmint-logo.svg" ]]; then
  cp "${ROOT_DIR}/onionmint/web/onionmint-logo.svg" "${APPDIR}/onionmint-worker.svg"
fi

cat >"${APPDIR}/onionmint-worker.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=OnionMint Worker
Comment=Share idle GPU/RAM in the 3-hop OnionMint AI mesh
Exec=onionmint-worker
Icon=onionmint-worker
Categories=Utility;Network;
Terminal=true
EOF

cat >"${APPDIR}/AppRun" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
HERE="$(dirname "$(readlink -f "$0")")"
APP_HOME="${HERE}/usr/share/onionmint"
VENV_DIR="${HOME}/.onionmint-worker/venv"
mkdir -p "${HOME}/.onionmint-worker"
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  python3 -m venv "${VENV_DIR}"
  "${VENV_DIR}/bin/pip" install --quiet --upgrade pip
  "${VENV_DIR}/bin/pip" install --quiet -r "${APP_HOME}/requirements.txt" numpy torch transformers safetensors huggingface_hub websockets
fi
export PYTHONPATH="${APP_HOME}:${PYTHONPATH:-}"
exec "${VENV_DIR}/bin/python" -m onionmint.worker.pipeline_stage --auto-slice "$@"
EOF
chmod 0755 "${APPDIR}/AppRun"

if command -v appimagetool >/dev/null 2>&1; then
  echo "[4/4] Packaging ${APPIMAGE_PATH} via appimagetool..."
  ARCH=x86_64 appimagetool "${APPDIR}" "${APPIMAGE_PATH}"
else
  echo "[4/4] appimagetool not installed; AppDir scaffold ready at ${APPDIR}."
fi

rm -rf "${DEB_ROOT}"
echo "Linux packaging complete."
