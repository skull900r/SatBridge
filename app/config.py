"""Atomic JSON configuration loader/saver, secret management, and UK Freesat regions."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from app.version import DEFAULT_DEVICE_ID, DEFAULT_FRIENDLY_NAME, DEFAULT_GITHUB_REPO

# Strict allowlist regexes for untrusted inputs
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
RCLONE_REMOTE_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_./ -]{0,200}$")
RCLONE_CONFIG_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]{1,250}$")
DEVICE_ID_RE = re.compile(r"^[0-9A-Fa-f]{8}$")

# Standard UK Freesat regional bouquets (Bouquet ID / Region ID metadata)
UK_FREESAT_REGIONS: Dict[str, Dict[str, Any]] = {
    "england_hd_west_midlands": {
        "label": "England HD: West Midlands",
        "bouquet_id": 272,
        "region_id": 11,
        "bbc_region": "BBC One West Midlands HD",
        "itv_region": "ITV1 Central West HD",
    },
    "england_hd_london": {
        "label": "England HD: London",
        "bouquet_id": 272,
        "region_id": 1,
        "bbc_region": "BBC One London HD",
        "itv_region": "ITV1 London HD",
    },
    "england_hd_north_west": {
        "label": "England HD: North West",
        "bouquet_id": 272,
        "region_id": 7,
        "bbc_region": "BBC One North West HD",
        "itv_region": "ITV1 Granada HD",
    },
    "england_hd_yorkshire": {
        "label": "England HD: Yorkshire",
        "bouquet_id": 272,
        "region_id": 12,
        "bbc_region": "BBC One Yorkshire HD",
        "itv_region": "ITV1 Yorkshire West HD",
    },
    "england_hd_north_east": {
        "label": "England HD: North East & Cumbria",
        "bouquet_id": 272,
        "region_id": 6,
        "bbc_region": "BBC One North East HD",
        "itv_region": "ITV1 Tyne Tees HD",
    },
    "england_hd_east_midlands": {
        "label": "England HD: East Midlands",
        "bouquet_id": 272,
        "region_id": 4,
        "bbc_region": "BBC One East Midlands HD",
        "itv_region": "ITV1 Central East HD",
    },
    "england_hd_east": {
        "label": "England HD: East",
        "bouquet_id": 272,
        "region_id": 3,
        "bbc_region": "BBC One East HD",
        "itv_region": "ITV1 Anglia West HD",
    },
    "england_hd_south": {
        "label": "England HD: South",
        "bouquet_id": 272,
        "region_id": 8,
        "bbc_region": "BBC One South HD",
        "itv_region": "ITV1 Meridian South HD",
    },
    "england_hd_south_east": {
        "label": "England HD: South East",
        "bouquet_id": 272,
        "region_id": 9,
        "bbc_region": "BBC One South East HD",
        "itv_region": "ITV1 Meridian South East HD",
    },
    "england_hd_west": {
        "label": "England HD: West",
        "bouquet_id": 272,
        "region_id": 10,
        "bbc_region": "BBC One West HD",
        "itv_region": "ITV1 West Country West HD",
    },
    "england_hd_south_west": {
        "label": "England HD: South West",
        "bouquet_id": 272,
        "region_id": 13,
        "bbc_region": "BBC One South West HD",
        "itv_region": "ITV1 West Country SW HD",
    },
    "scotland_hd_central": {
        "label": "Scotland HD: Central",
        "bouquet_id": 273,
        "region_id": 20,
        "bbc_region": "BBC One Scotland HD",
        "itv_region": "STV Central West HD",
    },
    "scotland_hd_north": {
        "label": "Scotland HD: North",
        "bouquet_id": 273,
        "region_id": 21,
        "bbc_region": "BBC One Scotland HD",
        "itv_region": "STV North HD",
    },
    "wales_hd": {
        "label": "Wales HD",
        "bouquet_id": 274,
        "region_id": 30,
        "bbc_region": "BBC One Wales HD",
        "itv_region": "ITV1 Wales HD",
    },
    "northern_ireland_hd": {
        "label": "Northern Ireland HD",
        "bouquet_id": 275,
        "region_id": 40,
        "bbc_region": "BBC One NI HD",
        "itv_region": "UTV HD",
    },
}

DEFAULT_REGION = "england_hd_west_midlands"


def get_base_dir() -> Path:
    """Return the root SatBridge installation directory."""
    env_base = os.environ.get("SATBRIDGE_BASE_DIR")
    if env_base:
        return Path(env_base).resolve()
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """Return the runtime data directory (overridable via SATBRIDGE_DATA_DIR for tests)."""
    env_data = os.environ.get("SATBRIDGE_DATA_DIR")
    if env_data:
        path = Path(env_data).resolve()
    else:
        path = get_base_dir() / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def is_mock_mode() -> bool:
    """Determine if SatBridge should operate in hardware/update/cloud mock mode."""
    mock_env = os.environ.get("SATBRIDGE_MOCK", "").strip().lower()
    if mock_env in {"1", "true", "yes", "on"}:
        return True
    dev_env = os.environ.get("SATBRIDGE_DEV", "").strip().lower()
    if dev_env in {"1", "true", "yes", "on"} and not Path("/dev/dvb/adapter0").exists():
        return True
    return False


def atomic_write_bytes(target: Path, data: bytes, mode: int = 0o640) -> None:
    """Atomically write bytes to target using a same-directory temp file and os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_json(target: Path, payload: Any, mode: int = 0o640) -> None:
    """Atomically serialize JSON to target."""
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(target, encoded, mode=mode)


def mask_token(token: Optional[str]) -> str:
    """Return a safe masked preview of a secret token without exposing raw credentials."""
    if not token:
        return ""
    if len(token) <= 8:
        return "****"
    prefix = token[:4]
    suffix = token[-4:]
    return f"{prefix}****{suffix}"


class AppConfig(BaseModel):
    """Validated appliance configuration stored in data/config.json."""

    friendly_name: str = Field(default=DEFAULT_FRIENDLY_NAME, min_length=1, max_length=64)
    device_id: str = Field(default=DEFAULT_DEVICE_ID)
    region: str = Field(default=DEFAULT_REGION)
    dvb_adapter: int = Field(default=0, ge=0, le=15)
    dvb_frontend: int = Field(default=0, ge=0, le=15)
    port: int = Field(default=5004, ge=1024, le=65535)
    lan_only_media: bool = Field(default=True)
    ssdp_enabled: bool = Field(default=True)
    github_repo: str = Field(default=DEFAULT_GITHUB_REPO)
    auto_update_enabled: bool = Field(default=False)
    gdrive_backup_enabled: bool = Field(default=False)
    gdrive_rclone_remote: str = Field(default="gdrive:Backups/SatBridge/snapshots")
    gdrive_rclone_config_path: str = Field(default="/opt/satbridge/data/rclone.conf")

    @field_validator("region")
    @classmethod
    def validate_region(cls, v: str) -> str:
        if v not in UK_FREESAT_REGIONS:
            raise ValueError(f"Unsupported UK Freesat region: {v}")
        return v

    @field_validator("github_repo")
    @classmethod
    def validate_github_repo(cls, v: str) -> str:
        if not GITHUB_REPO_RE.match(v):
            raise ValueError("github_repo must match 'owner/repo' allowlist format")
        return v

    @field_validator("gdrive_rclone_remote")
    @classmethod
    def validate_rclone_remote(cls, v: str) -> str:
        if not v or ".." in v or not RCLONE_REMOTE_RE.match(v):
            raise ValueError("Invalid rclone remote path")
        return v

    @field_validator("gdrive_rclone_config_path")
    @classmethod
    def validate_rclone_config_path(cls, v: str) -> str:
        if not v or ".." in v or not RCLONE_CONFIG_PATH_RE.match(v):
            raise ValueError("Invalid rclone config file path")
        return v

    @field_validator("device_id")
    @classmethod
    def validate_device_id(cls, v: str) -> str:
        if not DEVICE_ID_RE.match(v):
            raise ValueError("device_id must be 8 hexadecimal characters")
        return v.upper()


class ChannelEntry(BaseModel):
    """Validated Freesat channel metadata stored in data/channels.json."""

    lcn: int = Field(..., ge=1, le=9999)
    name: str = Field(..., min_length=1, max_length=120)
    service_id: int = Field(..., ge=1, le=65535)
    tsid: int = Field(default=0, ge=0, le=65535)
    onid: int = Field(default=2, ge=0, le=65535)
    frequency_khz: int = Field(..., ge=10700000, le=12750000)
    polarization: str = Field(..., pattern="^[HV]$")
    symbol_rate: int = Field(..., ge=1000000, le=45000000)
    delivery_system: str = Field(default="DVBS2", pattern="^DVBS2?$")
    modulation: str = Field(default="PSK/8")
    fec: str = Field(default="2/3")
    hd: bool = Field(default=True)
    encrypted: bool = Field(default=False)
    category: str = Field(default="General", min_length=1, max_length=64)
    logo_url: str = Field(default="/static/logos/default.svg", max_length=300)
    zap_name: str = Field(..., min_length=1, max_length=120)
    epg_id: str = Field(..., min_length=1, max_length=120)


class ChannelsFile(BaseModel):
    """Container for data/channels.json."""

    region: str = Field(default=DEFAULT_REGION)
    updated_at: str = Field(default="")
    channels: List[ChannelEntry] = Field(default_factory=list)


class SecretsConfig(BaseModel):
    """Sensitive credentials stored separately in data/secrets.json (chmod 0600)."""

    github_token: Optional[str] = Field(default=None)


class ConfigStore:
    """Manages loading and atomic saving of config, channels, and secrets."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.data_dir = data_dir or get_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "snapshots").mkdir(parents=True, exist_ok=True)

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.json"

    @property
    def channels_path(self) -> Path:
        return self.data_dir / "channels.json"

    @property
    def epg_path(self) -> Path:
        return self.data_dir / "epg.xml"

    @property
    def secrets_path(self) -> Path:
        return self.data_dir / "secrets.json"

    @property
    def dvb_conf_path(self) -> Path:
        return self.data_dir / "dvb_channels.conf"

    @property
    def restart_trigger_path(self) -> Path:
        return self.data_dir / ".restart-trigger"

    def load_config(self) -> AppConfig:
        if not self.config_path.exists():
            cfg = AppConfig()
            self.save_config(cfg)
            return cfg
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        return AppConfig.model_validate(raw)

    def save_config(self, cfg: AppConfig) -> None:
        atomic_write_json(self.config_path, cfg.model_dump(), mode=0o640)

    def load_channels(self) -> ChannelsFile:
        if not self.channels_path.exists():
            return ChannelsFile(region=self.load_config().region, channels=[])
        raw = json.loads(self.channels_path.read_text(encoding="utf-8"))
        return ChannelsFile.model_validate(raw)

    def save_channels(self, channels_file: ChannelsFile) -> None:
        atomic_write_json(self.channels_path, channels_file.model_dump(), mode=0o640)

    def get_channel_map(self) -> Dict[int, ChannelEntry]:
        return {ch.lcn: ch for ch in self.load_channels().channels if not ch.encrypted}

    def load_secrets(self) -> SecretsConfig:
        if not self.secrets_path.exists():
            return SecretsConfig()
        raw = json.loads(self.secrets_path.read_text(encoding="utf-8"))
        return SecretsConfig.model_validate(raw)

    def save_secrets(self, secrets: SecretsConfig) -> None:
        atomic_write_json(self.secrets_path, secrets.model_dump(), mode=0o600)

    def public_config_view(self) -> Dict[str, Any]:
        """Return config dict enriched with masked secret status (never raw tokens)."""
        cfg = self.load_config().model_dump()
        secrets = self.load_secrets()
        cfg["github_token_configured"] = bool(secrets.github_token)
        cfg["github_token_preview"] = mask_token(secrets.github_token)
        cfg["available_regions"] = {k: v["label"] for k, v in UK_FREESAT_REGIONS.items()}
        return cfg
