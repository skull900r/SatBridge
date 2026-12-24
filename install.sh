#!/usr/bin/env bash
set -euo pipefail

# SatBridge Idempotent Installer for Debian / Ubuntu / Linux Mint
INSTALL_DIR="/opt/satbridge"
SERVICE_USER="satbridge"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run install.sh as root (e.g. sudo ./install.sh)." >&2
  exit 1
fi

echo "==> Installing system dependencies..."
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip dvb-tools rsync ca-certificates curl

if ! command -v tsp >/dev/null 2>&1; then
  echo "NOTE: 'tsduck' (tsp) is not installed. Install tsduck from https://tsduck.io/download/tsduck/ for live single-mux Freesat NIT/BAT/SDT & Huffman EPG scanning."
fi

if command -v rclone >/dev/null 2>&1; then
  echo "==> rclone detected ($(rclone version | head -n 1))."
else
  echo "NOTE: 'rclone' is not installed. Install with 'sudo apt-get install -y rclone' if you want automatic Google Drive config backups."
fi

echo "==> Ensuring unprivileged system user '${SERVICE_USER}' (group: video)..."
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --no-create-home --home-dir "${INSTALL_DIR}" --shell /usr/sbin/nologin --groups video "${SERVICE_USER}"
else
  usermod -aG video "${SERVICE_USER}"
fi

echo "==> Syncing SatBridge files to ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}/data/snapshots" "${INSTALL_DIR}/data/update_staging" "${INSTALL_DIR}/data/app_backups"
rsync -a --delete "${SRC_DIR}/app/" "${INSTALL_DIR}/app/"
rsync -a --delete "${SRC_DIR}/systemd/" "${INSTALL_DIR}/systemd/"
install -m 0644 "${SRC_DIR}/requirements.txt" "${INSTALL_DIR}/requirements.txt"
install -m 0644 "${SRC_DIR}/README.md" "${INSTALL_DIR}/README.md"

# Preserve existing runtime state if already initialized
for f in config.json channels.json epg.xml; do
  if [[ ! -f "${INSTALL_DIR}/data/${f}" && -f "${SRC_DIR}/data/${f}" ]]; then
    install -m 0640 "${SRC_DIR}/data/${f}" "${INSTALL_DIR}/data/${f}"
  fi
done

echo "==> Setting up Python virtual environment..."
VENV_DIR="${INSTALL_DIR}/.venv"
SYS_PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
REBUILD_VENV=0
REBUILD_REASON=""

if [[ ! -d "${VENV_DIR}" ]]; then
  REBUILD_VENV=1
  REBUILD_REASON="missing"
elif [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  REBUILD_VENV=1
  REBUILD_REASON="missing interpreter"
elif [[ ! -d "${VENV_DIR}/lib/python${SYS_PY_VER}/site-packages" && ! -d "${VENV_DIR}/lib64/python${SYS_PY_VER}/site-packages" ]]; then
  VENV_CFG_VER="$(grep -E '^version(_info)?[[:space:]]*=' "${VENV_DIR}/pyvenv.cfg" 2>/dev/null | head -n 1 | cut -d= -f2- | xargs || true)"
  REBUILD_VENV=1
  REBUILD_REASON="Python version mismatch (venv: ${VENV_CFG_VER:-unknown}, system: ${SYS_PY_VER})"
elif [[ ! -x "${VENV_DIR}/bin/pip" ]] || ! "${VENV_DIR}/bin/python" -m pip --version >/dev/null 2>&1; then
  REBUILD_VENV=1
  REBUILD_REASON="broken pip"
fi

if [[ "${REBUILD_VENV}" -eq 1 ]]; then
  if [[ -d "${VENV_DIR}" ]]; then
    echo "==> Rebuilding Python virtual environment (${REBUILD_REASON})..."
    rm -rf "${VENV_DIR}.bak"
    mv "${VENV_DIR}" "${VENV_DIR}.bak"
  else
    echo "==> Creating Python virtual environment (Python ${SYS_PY_VER})..."
  fi
  python3 -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/python" -m pip install --upgrade pip --quiet
"${VENV_DIR}/bin/python" -m pip install -r "${INSTALL_DIR}/requirements.txt" --quiet
if [[ "${REBUILD_VENV}" -eq 1 && -d "${VENV_DIR}.bak" ]]; then
  rm -rf "${VENV_DIR}.bak"
fi

echo "==> Applying least-privilege ownership & permissions..."
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}"
chmod 0750 "${INSTALL_DIR}/data"
chmod 0750 "${INSTALL_DIR}/data/snapshots"
[[ -f "${INSTALL_DIR}/data/auth.json" ]] && chmod 0600 "${INSTALL_DIR}/data/auth.json"
[[ -f "${INSTALL_DIR}/data/secrets.json" ]] && chmod 0600 "${INSTALL_DIR}/data/secrets.json"
[[ -f "${INSTALL_DIR}/data/rclone.conf" ]] && chmod 0600 "${INSTALL_DIR}/data/rclone.conf"

echo "==> Installing systemd units..."
install -m 0644 "${INSTALL_DIR}/systemd/satbridge.service" /etc/systemd/system/satbridge.service
install -m 0644 "${INSTALL_DIR}/systemd/satbridge-restart.path" /etc/systemd/system/satbridge-restart.path
install -m 0644 "${INSTALL_DIR}/systemd/satbridge-restart.service" /etc/systemd/system/satbridge-restart.service
install -m 0644 "${INSTALL_DIR}/systemd/satbridge-usb-reset.path" /etc/systemd/system/satbridge-usb-reset.path
install -m 0644 "${INSTALL_DIR}/systemd/satbridge-usb-reset.service" /etc/systemd/system/satbridge-usb-reset.service
install -m 0644 "${INSTALL_DIR}/systemd/satbridge-update.service" /etc/systemd/system/satbridge-update.service
install -m 0644 "${INSTALL_DIR}/systemd/satbridge-update.timer" /etc/systemd/system/satbridge-update.timer

systemctl daemon-reload
systemctl enable --now satbridge-restart.path
systemctl enable --now satbridge-usb-reset.path
systemctl enable --now satbridge-update.timer
if [[ "${REBUILD_VENV}" -eq 1 ]]; then
  systemctl enable satbridge.service
  systemctl reset-failed satbridge.service 2>/dev/null || true
  systemctl restart satbridge.service
else
  systemctl enable --now satbridge.service
fi

if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  echo "==> Configuring UFW private-LAN rules for SatBridge (5004/tcp, 1900/udp)..."
  for subnet in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16; do
    ufw allow from "${subnet}" to any port 5004 proto tcp comment "SatBridge HTTP/Stream LAN" >/dev/null
    ufw allow from "${subnet}" to any port 1900 proto udp comment "SatBridge SSDP LAN" >/dev/null
  done
fi

echo "==> SatBridge installation complete!"
echo "    Dashboard: http://$(hostname -I | awk '{print $1}'):5004/"
