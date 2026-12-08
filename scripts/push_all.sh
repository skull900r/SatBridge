#!/usr/bin/env bash
set -euo pipefail

# SatBridge verification, GitHub push, and optional Google Drive mirror helper
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTEST_BIN="pytest"
if [[ -x "${ROOT_DIR}/.venv/bin/pytest" ]]; then
  PYTEST_BIN="${ROOT_DIR}/.venv/bin/pytest"
fi

echo "==> Running SatBridge test suite (SATBRIDGE_MOCK=1)..."
SATBRIDGE_MOCK=1 "${PYTEST_BIN}" -v

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "==> Initializing Git repository on branch 'main'..."
  git init -b main
else
  CURRENT_BRANCH="$(git symbolic-ref --short HEAD 2>/dev/null || true)"
  if [[ -n "${CURRENT_BRANCH}" && "${CURRENT_BRANCH}" != "main" ]]; then
    git branch -M main
  fi
fi

# Commit any staged changes if present
if ! git diff --cached --quiet 2>/dev/null; then
  echo "==> Committing staged changes..."
  git commit -m "Update SatBridge"
elif ! git rev-parse --verify HEAD >/dev/null 2>&1; then
  echo "==> Creating initial commit..."
  git add .
  git commit -m "Initial SatBridge v1.0.0 UK Freesat DVB-S2 appliance"
fi

if ! git remote get-url origin >/dev/null 2>&1; then
  echo "==> No 'origin' remote configured. Checking GitHub CLI authentication..."
  if ! gh auth status >/dev/null 2>&1; then
    echo "ERROR: GitHub CLI (gh) is not authenticated." >&2
    echo "Run 'gh auth login' and then re-run './scripts/push_all.sh', or run:" >&2
    echo "  gh repo create skull900r/satbridge --private --source=. --remote=origin --push" >&2
    exit 1
  fi
  gh repo create skull900r/satbridge --private --source=. --remote=origin
fi

echo "==> Pushing 'main' and tags to origin..."
git push -u origin main --follow-tags

GDRIVE_REMOTE="${SATBRIDGE_GDRIVE_MIRROR:-gdrive:Projects/SatBridge/repo/}"
if command -v rclone >/dev/null 2>&1; then
  if rclone listremotes 2>/dev/null | grep -q "^gdrive:"; then
    echo "==> Mirroring clean repository to ${GDRIVE_REMOTE}..."
    rclone sync "${ROOT_DIR}" "${GDRIVE_REMOTE}" \
      --exclude ".git/**" \
      --exclude "venv/**" \
      --exclude ".venv/**" \
      --exclude "__pycache__/**" \
      --exclude ".pytest_cache/**" \
      --exclude "data/**"
    echo "==> Google Drive mirror complete."
  else
    echo "==> Skipping Google Drive mirror: rclone remote 'gdrive:' not configured."
  fi
else
  echo "==> Skipping Google Drive mirror: rclone is not installed."
fi
