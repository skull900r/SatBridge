"""GitHub Release self-updater supporting public & private PAT repos, SHA-256 verification, and rollback."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import shutil
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import ConfigStore, atomic_write_bytes, get_base_dir, is_mock_mode
from app.version import __version__

MAX_APP_BACKUPS = 2
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


class UpdateError(Exception):
    """Raised when an update check, verification, or apply step fails."""


class UpdateConflictError(UpdateError):
    """Raised when applying an update while the tuner is busy."""


def parse_version_tuple(version_str: str) -> Tuple[int, int, int]:
    """Parse a semantic version tag like 'v1.1.0' or '1.0.0' into a comparable tuple."""
    m = SEMVER_RE.match(version_str.strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sha256sums(content: str) -> Dict[str, str]:
    """Parse standard GNU sha256sum manifest lines into {filename: hex_digest}."""
    mapping: Dict[str, str] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            digest = parts[0].lower()
            fname = parts[-1].lstrip("*")
            if re.fullmatch(r"[0-9a-f]{64}", digest):
                mapping[Path(fname).name] = digest
    return mapping


def _build_mock_release_tarball(version: str = "1.1.0") -> Tuple[str, bytes, str]:
    """Build a valid mock release tarball and SHA256SUMS manifest for end-to-end verification."""
    tar_name = f"satbridge-v{version}.tar.gz"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        sample_files = {
            f"satbridge-v{version}/app/version.py": (
                f'APP_NAME = "SatBridge"\n__version__ = "{version}"\n'
                'DEFAULT_GITHUB_REPO = "skull900r/satbridge"\n'
            ).encode("utf-8"),
            f"satbridge-v{version}/requirements.txt": b"fastapi>=0.115.0,<1.0.0\n",
        }
        for name, data in sample_files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    tar_bytes = buf.getvalue()
    digest = hashlib.sha256(tar_bytes).hexdigest()
    sums = f"{digest}  {tar_name}\n"
    return tar_name, tar_bytes, sums


class UpdateManager:
    """Checks, downloads, verifies, applies, and rolls back GitHub Release updates."""

    def __init__(self, config_store: ConfigStore, base_dir: Optional[Path] = None) -> None:
        self.config_store = config_store
        self.base_dir = base_dir or get_base_dir()
        self.staging_dir = self.config_store.data_dir / "update_staging"
        self.app_backups_dir = self.config_store.data_dir / "app_backups"
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.app_backups_dir.mkdir(parents=True, exist_ok=True)

    def _github_headers(self, token: Optional[str], accept: str = "application/vnd.github+json") -> Dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": f"SatBridge/{__version__}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def check_for_update(self) -> Dict[str, Any]:
        """Check GitHub Releases (public or private PAT) for a newer SatBridge release."""
        cfg = self.config_store.load_config()
        secrets = self.config_store.load_secrets()
        is_private_auth = bool(secrets.github_token)

        if is_mock_mode():
            latest_tag = "v1.2.0"
            latest_ver = latest_tag.lstrip("v")
            update_available = parse_version_tuple(latest_ver) > parse_version_tuple(__version__)
            return {
                "repo": cfg.github_repo,
                "current_version": __version__,
                "latest_version": latest_ver,
                "tag_name": latest_tag,
                "published_at": "2026-12-11T12:00:00Z",
                "release_notes": (
                    "Mock release v1.2.0:\n"
                    "- Improved Freesat HD regional bouquet matching\n"
                    "- Hardened backup & Google Drive rclone sync telemetry\n"
                    "- Verified SHA-256 self-updater with automatic rollback"
                ),
                "is_private_auth": is_private_auth,
                "update_available": update_available,
                "mock_mode": True,
                "assets": [
                    {"name": "satbridge-v1.2.0.tar.gz", "api_url": "https://api.github.com/repos/mock/assets/1"},
                    {"name": "SHA256SUMS", "api_url": "https://api.github.com/repos/mock/assets/2"},
                ],
            }

        url = f"https://api.github.com/repos/{cfg.github_repo}/releases/latest"
        async with httpx.AsyncClient(timeout=20.0, verify=True, follow_redirects=True) as client:
            resp = await client.get(url, headers=self._github_headers(secrets.github_token))
            if resp.status_code == 404:
                raise UpdateError(
                    f"Release not found for {cfg.github_repo}. "
                    "If this is a private repository, configure a read-only GitHub PAT in Settings."
                )
            if resp.status_code in {401, 403}:
                raise UpdateError("GitHub API authentication failed or rate-limited. Check your PAT.")
            if resp.status_code != 200:
                raise UpdateError(f"GitHub API returned HTTP {resp.status_code}.")
            data = resp.json()

        tag_name = str(data.get("tag_name", "")).strip()
        latest_ver = tag_name.lstrip("v")
        update_available = parse_version_tuple(latest_ver) > parse_version_tuple(__version__)
        assets = [
            {
                "name": a.get("name", ""),
                "api_url": a.get("url", ""),
                "browser_download_url": a.get("browser_download_url", ""),
            }
            for a in data.get("assets", [])
        ]
        return {
            "repo": cfg.github_repo,
            "current_version": __version__,
            "latest_version": latest_ver,
            "tag_name": tag_name,
            "published_at": data.get("published_at", ""),
            "release_notes": data.get("body", ""),
            "is_private_auth": is_private_auth,
            "update_available": update_available,
            "mock_mode": False,
            "assets": assets,
        }

    def _snapshot_app_code(self) -> Path:
        """Snapshot current app/ directory into data/app_backups/ (retaining newest 2)."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        backup_dir = self.app_backups_dir / f"app-v{__version__}-{stamp}"
        src_app = self.base_dir / "app"
        if src_app.exists():
            shutil.copytree(src_app, backup_dir / "app", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            (backup_dir / "app").mkdir(parents=True, exist_ok=True)
        self._prune_app_backups()
        return backup_dir

    def _prune_app_backups(self) -> None:
        backups = sorted(
            [p for p in self.app_backups_dir.iterdir() if p.is_dir() and p.name.startswith("app-")],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in backups[MAX_APP_BACKUPS:]:
            shutil.rmtree(old, ignore_errors=True)

    def _safe_extract_release(self, tar_path: Path, dest_dir: Path) -> Path:
        """Safely extract a release tarball, rejecting path traversal and symlinks."""
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_resolved = dest_dir.resolve()

        with tarfile.open(tar_path, mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise UpdateError(f"Disallowed special file in release archive: {member.name}")
                if member.name.startswith("/") or ".." in Path(member.name).parts:
                    raise UpdateError(f"Unsafe path in release archive: {member.name}")
                target = (dest_dir / member.name).resolve()
                if dest_resolved not in target.parents and target != dest_resolved:
                    raise UpdateError(f"Archive path escapes staging directory: {member.name}")
            tf.extractall(path=dest_dir, filter="data")

        # Locate root directory inside extracted archive (either top-level or single nested folder)
        if (dest_dir / "app").is_dir():
            return dest_dir
        subdirs = [p for p in dest_dir.iterdir() if p.is_dir()]
        if len(subdirs) == 1 and (subdirs[0] / "app").is_dir():
            return subdirs[0]
        raise UpdateError("Release archive does not contain an 'app/' directory.")

    def touch_restart_trigger(self) -> None:
        """Touch data/.restart-trigger so satbridge-restart.path restarts the service without sudo."""
        payload = f"restart-requested-at={datetime.now(timezone.utc).isoformat()}\n".encode("utf-8")
        atomic_write_bytes(self.config_store.restart_trigger_path, payload, mode=0o640)

    async def apply_update(self, tuner_busy: bool, force: bool = False) -> Dict[str, Any]:
        """Download, SHA-256 verify, snapshot, apply release, and trigger service restart."""
        if tuner_busy and not force:
            raise UpdateConflictError("Tuner is currently streaming or scanning. Pass force=true to override.")

        info = await self.check_for_update()
        secrets = self.config_store.load_secrets()

        # Clean staging dir
        if self.staging_dir.exists():
            shutil.rmtree(self.staging_dir)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

        if is_mock_mode():
            tar_name, tar_bytes, sums_text = _build_mock_release_tarball(info["latest_version"])
            tar_path = self.staging_dir / tar_name
            sums_path = self.staging_dir / "SHA256SUMS"
            atomic_write_bytes(tar_path, tar_bytes, mode=0o640)
            atomic_write_bytes(sums_path, sums_text.encode("utf-8"), mode=0o640)
        else:
            assets = info.get("assets", [])
            tar_asset = next((a for a in assets if a["name"].endswith(".tar.gz")), None)
            sums_asset = next((a for a in assets if a["name"] == "SHA256SUMS"), None)
            if not tar_asset or not sums_asset:
                raise UpdateError("Release is missing required .tar.gz archive or SHA256SUMS asset.")

            tar_name = tar_asset["name"]
            tar_path = self.staging_dir / tar_name
            sums_path = self.staging_dir / "SHA256SUMS"

            async with httpx.AsyncClient(timeout=120.0, verify=True, follow_redirects=True) as client:
                for asset, out_path in ((sums_asset, sums_path), (tar_asset, tar_path)):
                    # Use GitHub API asset endpoint with octet-stream for private repos (and public)
                    dl_url = asset["api_url"] if secrets.github_token else asset["browser_download_url"]
                    if not dl_url.startswith("https://"):
                        raise UpdateError("Refusing non-HTTPS release asset download URL.")
                    headers = self._github_headers(
                        secrets.github_token,
                        accept="application/octet-stream",
                    )
                    resp = await client.get(dl_url, headers=headers)
                    if resp.status_code != 200:
                        raise UpdateError(f"Failed to download {asset['name']} (HTTP {resp.status_code}).")
                    atomic_write_bytes(out_path, resp.content, mode=0o640)

        # Verify SHA-256 digest before extraction
        sums_map = parse_sha256sums(sums_path.read_text(encoding="utf-8"))
        expected_digest = sums_map.get(tar_name)
        if not expected_digest:
            raise UpdateError(f"SHA256SUMS does not contain an entry for {tar_name}.")
        actual_digest = _sha256_file(tar_path)
        if actual_digest != expected_digest:
            raise UpdateError("SHA-256 verification failed for downloaded release tarball.")

        # Extract into staging and validate layout
        extracted_root = self._safe_extract_release(tar_path, self.staging_dir / "extracted")

        # Snapshot current app/ before applying
        backup_dir = self._snapshot_app_code()

        deps_updated = False
        if not is_mock_mode():
            # Swap app/ atomically via temp sibling directory
            live_app = self.base_dir / "app"
            next_app = self.base_dir / ".app_next"
            prev_app = self.base_dir / ".app_prev"
            if next_app.exists():
                shutil.rmtree(next_app)
            if prev_app.exists():
                shutil.rmtree(prev_app)
            shutil.copytree(extracted_root / "app", next_app)
            if live_app.exists():
                os.replace(live_app, prev_app)
            os.replace(next_app, live_app)
            if prev_app.exists():
                shutil.rmtree(prev_app, ignore_errors=True)

            # Update systemd unit files if bundled
            extracted_systemd = extracted_root / "systemd"
            if extracted_systemd.is_dir():
                live_systemd = self.base_dir / "systemd"
                live_systemd.mkdir(parents=True, exist_ok=True)
                for unit in extracted_systemd.iterdir():
                    if unit.is_file():
                        atomic_write_bytes(live_systemd / unit.name, unit.read_bytes(), mode=0o644)

            # Update Python dependencies if requirements.txt changed
            new_req = extracted_root / "requirements.txt"
            old_req = self.base_dir / "requirements.txt"
            if new_req.is_file():
                new_bytes = new_req.read_bytes()
                old_bytes = old_req.read_bytes() if old_req.is_file() else b""
                if new_bytes != old_bytes:
                    atomic_write_bytes(old_req, new_bytes, mode=0o644)
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-m",
                        "pip",
                        "install",
                        "-r",
                        str(old_req),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=180.0)
                    if proc.returncode != 0:
                        raise UpdateError(f"pip install failed: {stderr.decode('utf-8', errors='ignore')}")
                    deps_updated = True

        self.touch_restart_trigger()
        return {
            "status": "applied",
            "mock_mode": is_mock_mode(),
            "previous_version": __version__,
            "target_version": info["latest_version"],
            "sha256_verified": actual_digest,
            "backup_snapshot": backup_dir.name,
            "deps_updated": deps_updated,
            "restart_triggered": True,
        }

    def list_app_backups(self) -> List[str]:
        return [
            p.name
            for p in sorted(
                [p for p in self.app_backups_dir.iterdir() if p.is_dir() and p.name.startswith("app-")],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        ]

    def rollback_update(self) -> Dict[str, Any]:
        """Restore the most recent app/ code snapshot from data/app_backups/ and trigger restart."""
        backups = sorted(
            [p for p in self.app_backups_dir.iterdir() if p.is_dir() and p.name.startswith("app-")],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not backups:
            raise UpdateError("No previous application backup snapshots available for rollback.")

        latest = backups[0]
        snap_app = latest / "app"
        if not snap_app.is_dir():
            raise UpdateError(f"Backup snapshot {latest.name} is corrupted (missing app/).")

        if not is_mock_mode():
            live_app = self.base_dir / "app"
            next_app = self.base_dir / ".app_rollback_next"
            prev_app = self.base_dir / ".app_rollback_prev"
            if next_app.exists():
                shutil.rmtree(next_app)
            if prev_app.exists():
                shutil.rmtree(prev_app)
            shutil.copytree(snap_app, next_app)
            if live_app.exists():
                os.replace(live_app, prev_app)
            os.replace(next_app, live_app)
            if prev_app.exists():
                shutil.rmtree(prev_app, ignore_errors=True)

        self.touch_restart_trigger()
        return {
            "status": "rolled_back",
            "mock_mode": is_mock_mode(),
            "restored_snapshot": latest.name,
            "restart_triggered": True,
        }
