#!/usr/bin/env bash
set -euo pipefail

# Local helper: runs pytest in mock mode, pushes to GitHub, and optionally mirrors to Google Drive.
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "==> Running SatBridge test suite (SATBRIDGE_MOCK=1)..."
SATBRIDGE_MOCK=1 pytest -v

echo "==> Pushing commits and tags to origin..."
git push origin HEAD
git push origin --tags

GDRIVE_REMOTE="${SATBRIDGE_GDRIVE_MIRROR:-gdrive:Backups/SatBridge/repo}"
if command -v rclone >/dev/null 2>&1; then
  if rclone listremotes | grep -q "^${GDRIVE_REMOTE%%:*}:"; then
    echo "==> Mirroring repository to Google Drive ($GDRIVE_REMOTE)..."
    rclone sync "$ROOT_DIR" "$GDRIVE_REMOTE" \
      --exclude ".git/**" \
      --exclude ".venv/**" \
      --exclude "__pycache__/**" \
      --exclude ".pytest_cache/**" \
      --exclude "data/auth.json" \
      --exclude "data/secrets.json" \
      --exclude "data/rclone.conf"
    echo "==> Google Drive mirror complete."
  else
    echo "==> Skipping Google Drive mirror: rclone remote '${GDRIVE_REMOTE%%:*}:' not configured."
  fi
else
  echo "==> Skipping Google Drive mirror: rclone is not installed."
fi
