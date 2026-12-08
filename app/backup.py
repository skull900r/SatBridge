"""Verified .tar.gz config export, hardened restore, local snapshots, and rclone GDrive sync."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import shutil
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import (
    AppConfig,
    ChannelsFile,
    ConfigStore,
    atomic_write_bytes,
    is_mock_mode,
)
from app.version import __version__

MAX_RESTORE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_LOCAL_SNAPSHOTS = 5
MAX_REMOTE_BACKUPS = 10

PUBLIC_BACKUP_FILES = ("config.json", "channels.json", "dvb_channels.conf")
SECRET_BACKUP_FILES = ("auth.json", "secrets.json")
ALLOWED_ARCHIVE_MEMBERS = frozenset({"manifest.json", *PUBLIC_BACKUP_FILES, *SECRET_BACKUP_FILES})
SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")


class BackupError(Exception):
    """Raised on invalid or unsafe backup archives."""


class BackupConflictError(BackupError):
    """Raised when restore is attempted while tuner is active."""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _deterministic_tar_bytes(files: Dict[str, bytes]) -> bytes:
    """Create a deterministic gzip-compressed tar archive in memory."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
        for name in sorted(files.keys()):
            content = files[name]
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = "satbridge"
            info.gname = "satbridge"
            info.mode = 0o600 if name in SECRET_BACKUP_FILES else 0o640
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


class BackupManager:
    """Handles verified backup export, sanitized restore, local snapshots, and rclone GDrive sync."""

    def __init__(self, config_store: ConfigStore) -> None:
        self.config_store = config_store
        self.snapshots_dir = self.config_store.data_dir / "snapshots"
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self._gdrive_status: Dict[str, Any] = {
            "enabled": False,
            "rclone_available": shutil.which("rclone") is not None,
            "last_sync_at": None,
            "last_status": "never",
            "last_error": None,
            "last_filename": None,
            "remote_backups_kept": 0,
        }

    def export_backup(self, include_secrets: bool = False) -> Tuple[str, bytes]:
        """Build a verified .tar.gz backup archive with manifest.json SHA-256 digests."""
        now = datetime.now(timezone.utc)
        filename = f"satbridge-backup-{now.strftime('%Y%m%d-%H%M%S')}.tar.gz"

        target_names = list(PUBLIC_BACKUP_FILES)
        if include_secrets:
            target_names.extend(SECRET_BACKUP_FILES)

        collected: Dict[str, bytes] = {}
        digests: Dict[str, str] = {}
        for name in target_names:
            path = self.config_store.data_dir / name
            if path.exists() and path.is_file():
                data = path.read_bytes()
                collected[name] = data
                digests[name] = _sha256_hex(data)

        manifest = {
            "app_version": __version__,
            "created_at": now.isoformat(),
            "include_secrets": include_secrets,
            "files": digests,
        }
        collected["manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        return filename, _deterministic_tar_bytes(collected)

    def create_snapshot(self, reason: str = "manual", include_secrets: bool = False) -> Dict[str, Any]:
        """Save a local timestamped snapshot into data/snapshots/ and retain the newest 5."""
        safe_reason = re.sub(r"[^a-z0-9_-]+", "-", reason.lower()).strip("-") or "manual"
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d-%H%M%S-%f")
        snapshot_id = f"snapshot-{stamp}-{safe_reason}"
        _, archive_bytes = self.export_backup(include_secrets=include_secrets)
        dest = self.snapshots_dir / f"{snapshot_id}.tar.gz"
        atomic_write_bytes(dest, archive_bytes, mode=0o640)
        self._prune_local_snapshots()
        return {
            "snapshot_id": snapshot_id,
            "filename": dest.name,
            "size_bytes": len(archive_bytes),
            "created_at": now.isoformat(),
            "reason": safe_reason,
        }

    def _prune_local_snapshots(self) -> None:
        snaps = sorted(
            self.snapshots_dir.glob("snapshot-*.tar.gz"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in snaps[MAX_LOCAL_SNAPSHOTS:]:
            try:
                old.unlink()
            except OSError:
                pass

    def list_snapshots(self) -> Dict[str, Any]:
        """List local snapshots and current Google Drive rclone sync telemetry."""
        cfg = self.config_store.load_config()
        items: List[Dict[str, Any]] = []
        for path in sorted(
            self.snapshots_dir.glob("snapshot-*.tar.gz"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        ):
            st = path.stat()
            items.append(
                {
                    "snapshot_id": path.name.removesuffix(".tar.gz"),
                    "filename": path.name,
                    "size_bytes": st.st_size,
                    "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                }
            )
        gdrive = dict(self._gdrive_status)
        gdrive["enabled"] = cfg.gdrive_backup_enabled
        gdrive["remote"] = cfg.gdrive_rclone_remote
        gdrive["rclone_available"] = True if is_mock_mode() else (shutil.which("rclone") is not None)
        return {"snapshots": items, "gdrive": gdrive}

    def validate_and_extract(self, archive_bytes: bytes) -> Dict[str, bytes]:
        """Strictly sanitize, verify SHA-256 digests, and validate Pydantic schemas in memory."""
        if not archive_bytes:
            raise BackupError("Uploaded backup archive is empty.")
        if len(archive_bytes) > MAX_RESTORE_BYTES:
            raise BackupError(f"Backup archive exceeds maximum allowed size ({MAX_RESTORE_BYTES} bytes).")

        extracted: Dict[str, bytes] = {}
        try:
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
                members = tf.getmembers()
                if not members:
                    raise BackupError("Backup archive contains no files.")
                for member in members:
                    # Reject symlinks, hardlinks, FIFOs, devices, directories, etc.
                    if not member.isfile():
                        raise BackupError(f"Disallowed non-regular tar member: {member.name}")
                    # Reject absolute paths or path traversal
                    if member.name.startswith("/") or ".." in Path(member.name).parts or "\\" in member.name:
                        raise BackupError(f"Unsafe path in archive: {member.name}")
                    if member.name not in ALLOWED_ARCHIVE_MEMBERS:
                        raise BackupError(f"File not in strict restore allowlist: {member.name}")
                    if member.size > MAX_RESTORE_BYTES:
                        raise BackupError(f"Member exceeds size limit: {member.name}")
                    fh = tf.extractfile(member)
                    if fh is None:
                        raise BackupError(f"Unable to read archive member: {member.name}")
                    extracted[member.name] = fh.read()
        except tarfile.TarError as exc:
            raise BackupError(f"Invalid or corrupted .tar.gz archive: {exc}") from exc

        if "manifest.json" not in extracted:
            raise BackupError("Backup archive is missing required manifest.json.")

        try:
            manifest = json.loads(extracted["manifest.json"].decode("utf-8"))
        except Exception as exc:
            raise BackupError(f"Invalid manifest.json: {exc}") from exc

        manifest_files = manifest.get("files")
        if not isinstance(manifest_files, dict):
            raise BackupError("manifest.json missing valid 'files' digest map.")

        # Ensure every non-manifest file in archive is listed in manifest and matches SHA-256
        for fname, content in extracted.items():
            if fname == "manifest.json":
                continue
            expected = manifest_files.get(fname)
            if not isinstance(expected, str):
                raise BackupError(f"Archive contains unlisted file: {fname}")
            actual = _sha256_hex(content)
            if actual != expected:
                raise BackupError(f"SHA-256 digest mismatch for {fname}.")

        # Ensure every file declared in manifest is actually present in archive
        for fname in manifest_files:
            if fname not in extracted:
                raise BackupError(f"Manifest declares missing file: {fname}")

        # Validate config.json and channels.json against Pydantic models before touching live state
        if "config.json" in extracted:
            try:
                AppConfig.model_validate(json.loads(extracted["config.json"].decode("utf-8")))
            except Exception as exc:
                raise BackupError(f"Invalid config.json in backup: {exc}") from exc

        if "channels.json" in extracted:
            try:
                ChannelsFile.model_validate(json.loads(extracted["channels.json"].decode("utf-8")))
            except Exception as exc:
                raise BackupError(f"Invalid channels.json in backup: {exc}") from exc

        return extracted

    def restore_backup(self, archive_bytes: bytes, tuner_busy: bool) -> Dict[str, Any]:
        """Validate, snapshot current state, and atomically apply a backup archive."""
        if tuner_busy:
            raise BackupConflictError("Cannot restore backup while tuner is streaming or scanning.")

        extracted = self.validate_and_extract(archive_bytes)
        pre_snapshot = self.create_snapshot(reason="pre-restore", include_secrets=False)

        restored_files: List[str] = []
        for fname, content in extracted.items():
            if fname == "manifest.json":
                continue
            mode = 0o600 if fname in SECRET_BACKUP_FILES else 0o640
            atomic_write_bytes(self.config_store.data_dir / fname, content, mode=mode)
            restored_files.append(fname)

        return {
            "restored_files": sorted(restored_files),
            "pre_restore_snapshot": pre_snapshot["snapshot_id"],
        }

    def restore_snapshot(self, snapshot_id: str, tuner_busy: bool) -> Dict[str, Any]:
        """Restore a named local snapshot from data/snapshots/."""
        if not SNAPSHOT_ID_RE.match(snapshot_id) or ".." in snapshot_id or "/" in snapshot_id:
            raise BackupError("Invalid snapshot identifier.")
        snap_path = (self.snapshots_dir / f"{snapshot_id}.tar.gz").resolve()
        if snap_path.parent != self.snapshots_dir.resolve() or not snap_path.exists():
            raise BackupError(f"Snapshot not found: {snapshot_id}")
        return self.restore_backup(snap_path.read_bytes(), tuner_busy=tuner_busy)

    async def sync_snapshot_to_gdrive(self, force: bool = False) -> Dict[str, Any]:
        """Upload a sanitized backup archive (no secrets) to Google Drive via rclone."""
        cfg = self.config_store.load_config()
        now_iso = datetime.now(timezone.utc).isoformat()

        if not cfg.gdrive_backup_enabled and not force:
            return {
                "synced": False,
                "status": "disabled",
                "detail": "Google Drive rclone backup is disabled in config.json.",
            }

        filename, archive_bytes = self.export_backup(include_secrets=False)

        if is_mock_mode():
            self._gdrive_status.update(
                {
                    "enabled": cfg.gdrive_backup_enabled,
                    "rclone_available": True,
                    "last_sync_at": now_iso,
                    "last_status": "ok (mock)",
                    "last_error": None,
                    "last_filename": filename,
                    "remote_backups_kept": min(MAX_REMOTE_BACKUPS, self._gdrive_status.get("remote_backups_kept", 0) + 1),
                }
            )
            return {
                "synced": True,
                "mock": True,
                "filename": filename,
                "remote": cfg.gdrive_rclone_remote,
                "status": "ok (mock)",
                "synced_at": now_iso,
            }

        rclone_bin = shutil.which("rclone")
        if not rclone_bin:
            err = "rclone binary is not installed on this host."
            self._gdrive_status.update(
                {
                    "rclone_available": False,
                    "last_sync_at": now_iso,
                    "last_status": "unavailable",
                    "last_error": err,
                }
            )
            return {"synced": False, "status": "unavailable", "detail": err}

        rclone_cfg = Path(cfg.gdrive_rclone_config_path)
        if not rclone_cfg.exists():
            err = f"rclone config not found at {rclone_cfg}"
            self._gdrive_status.update(
                {
                    "rclone_available": True,
                    "last_sync_at": now_iso,
                    "last_status": "unconfigured",
                    "last_error": err,
                }
            )
            return {"synced": False, "status": "unconfigured", "detail": err}

        tmp_archive = self.snapshots_dir / f".upload-{filename}"
        atomic_write_bytes(tmp_archive, archive_bytes, mode=0o640)
        remote_dir = cfg.gdrive_rclone_remote.rstrip("/")
        remote_target = f"{remote_dir}/{filename}"

        try:
            proc = await asyncio.create_subprocess_exec(
                rclone_bin,
                "--config",
                str(rclone_cfg),
                "copyto",
                str(tmp_archive),
                remote_target,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120.0)
            if proc.returncode != 0:
                err = stderr.decode("utf-8", errors="ignore").strip() or "rclone upload failed"
                self._gdrive_status.update(
                    {
                        "last_sync_at": now_iso,
                        "last_status": "error",
                        "last_error": err,
                    }
                )
                return {"synced": False, "status": "error", "detail": err}

            # Prune remote archives older than newest MAX_REMOTE_BACKUPS
            kept = await self._prune_remote_backups(rclone_bin, rclone_cfg, remote_dir)
            self._gdrive_status.update(
                {
                    "last_sync_at": now_iso,
                    "last_status": "ok",
                    "last_error": None,
                    "last_filename": filename,
                    "remote_backups_kept": kept,
                }
            )
            return {
                "synced": True,
                "mock": False,
                "filename": filename,
                "remote": remote_target,
                "remote_backups_kept": kept,
                "status": "ok",
                "synced_at": now_iso,
            }
        finally:
            try:
                tmp_archive.unlink()
            except OSError:
                pass

    async def _prune_remote_backups(self, rclone_bin: str, rclone_cfg: Path, remote_dir: str) -> int:
        proc = await asyncio.create_subprocess_exec(
            rclone_bin,
            "--config",
            str(rclone_cfg),
            "lsf",
            "--files-only",
            remote_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        if proc.returncode != 0:
            return 0
        files = sorted(
            [
                line.strip()
                for line in stdout.decode("utf-8", errors="ignore").splitlines()
                if line.strip().startswith("satbridge-backup-") and line.strip().endswith(".tar.gz")
            ],
            reverse=True,
        )
        for old_name in files[MAX_REMOTE_BACKUPS:]:
            del_proc = await asyncio.create_subprocess_exec(
                rclone_bin,
                "--config",
                str(rclone_cfg),
                "deletefile",
                f"{remote_dir}/{old_name}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(del_proc.communicate(), timeout=30.0)
        return min(len(files), MAX_REMOTE_BACKUPS)
