"""Comprehensive pytest suite for SatBridge (run with SATBRIDGE_MOCK=1 pytest)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
from fastapi.testclient import TestClient

from app.backup import MAX_RESTORE_BYTES
from app.freesat import (
    classify_lcn_category,
    decode_freesat_huffman,
    filter_and_map_services,
    parse_tsduck_eit_json,
    parse_tsduck_tables_json,
)
from app.main import create_app
from app.security import is_private_lan_ip


@pytest.fixture(autouse=True)
def _force_mock_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SATBRIDGE_MOCK", "1")


@pytest.fixture()
def isolated_app(tmp_path: Path):
    data_dir = tmp_path / "data"
    base_dir = tmp_path / "base"
    (base_dir / "app").mkdir(parents=True)
    (base_dir / "app" / "version.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    app = create_app(data_dir=data_dir, base_dir=base_dir)
    with TestClient(app) as client:
        yield app, client, data_dir, base_dir


def _setup_and_login(client: TestClient, password: str = "Sup3rS3curePass!") -> str:
    resp = client.post("/api/auth/setup", json={"password": password})
    assert resp.status_code == 200, resp.text
    csrf = resp.json()["csrf_token"]
    assert csrf
    return csrf


def _make_tar_gz(members: Dict[str, bytes], symlinks: Dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o640
            tf.addfile(info, io.BytesIO(data))
        for link_name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name=link_name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. HDHomeRun Discovery, M3U, XMLTV, & Security Headers
# ---------------------------------------------------------------------------
def test_hdhomerun_discovery_m3u_xmltv_and_headers(isolated_app) -> None:
    _, client, _, _ = isolated_app

    r_disc = client.get("/discover.json")
    assert r_disc.status_code == 200
    assert r_disc.headers["X-Content-Type-Options"] == "nosniff"
    assert r_disc.headers["X-Frame-Options"] == "DENY"
    assert r_disc.headers["Referrer-Policy"] == "no-referrer"
    assert "default-src 'self'" in r_disc.headers["Content-Security-Policy"]
    disc = r_disc.json()
    assert disc["FriendlyName"] == "SatBridge Freesat Tuner"
    assert disc["TunerCount"] == 1
    assert disc["LineupURL"].endswith("/lineup.json")

    r_dev = client.get("/device.xml")
    assert r_dev.status_code == 200
    assert "urn:schemas-upnp-org:device:MediaServer:1" in r_dev.text

    r_status = client.get("/lineup_status.json")
    assert r_status.status_code == 200
    assert r_status.json()["ScanInProgress"] == 0

    r_lineup = client.get("/lineup.json")
    assert r_lineup.status_code == 200
    lineup = r_lineup.json()
    guide_map = {item["GuideNumber"]: item["GuideName"] for item in lineup}
    assert guide_map["101"] == "BBC One West Midlands HD"
    assert guide_map["102"] == "BBC Two HD"
    assert guide_map["103"] == "ITV1 Central West HD"
    assert guide_map["104"] == "Channel 4 HD"
    assert guide_map["105"] == "Channel 5 HD"

    r_m3u = client.get("/playlist.m3u")
    assert r_m3u.status_code == 200
    m3u_lines = r_m3u.text.strip().splitlines()
    assert m3u_lines[0].startswith('#EXTM3U url-tvg="http://')
    assert '/epg.xml" x-tvg-url="http://' in m3u_lines[0]
    assert m3u_lines[0].endswith('/epg.xml"')
    assert "BBC One West Midlands HD" in r_m3u.text
    assert "/stream/101" in r_m3u.text

    r_epg = client.get("/epg.xml")
    assert r_epg.status_code == 200
    root = ET.fromstring(r_epg.content)
    assert root.tag == "tv"
    channels = root.findall("channel")
    programmes = root.findall("programme")
    assert len(channels) == 5
    assert len(programmes) >= 15
    epg_channel_ids = {ch.attrib["id"] for ch in channels}

    extinf_lines = [ln for ln in m3u_lines if ln.startswith("#EXTINF:")]
    assert len(extinf_lines) == 5
    for ln in extinf_lines:
        tvg_id_m = re.search(r'tvg-id="([^"]+)"', ln)
        group_m = re.search(r'group-title="([^"]+)"', ln)
        logo_m = re.search(r'tvg-logo="([^"]+)"', ln)
        assert tvg_id_m and tvg_id_m.group(1) in epg_channel_ids
        assert group_m and group_m.group(1) == "Entertainment"
        assert logo_m and "/static/logos/" in logo_m.group(1)
        logo_path = "/" + logo_m.group(1).split("/", 3)[-1]
        assert client.get(logo_path).status_code == 200

    badge_resp = client.get("/static/logos/ch/101.svg")
    assert badge_resp.status_code == 200
    assert badge_resp.headers["content-type"].startswith("image/svg+xml")
    assert "BBC" in badge_resp.text


# ---------------------------------------------------------------------------
# 2. Mock MPEG-TS Streaming & Command-Injection Rejection
# ---------------------------------------------------------------------------
def test_mock_ts_streaming_and_injection_rejection(isolated_app) -> None:
    _, client, _, _ = isolated_app

    r_stream = client.get("/stream/101?mock_chunks=3")
    assert r_stream.status_code == 200
    assert r_stream.headers["content-type"].startswith("video/mp2t")
    body = r_stream.content
    assert len(body) > 0
    assert len(body) % 188 == 0
    # Every MPEG-TS packet must start with sync byte 0x47
    for offset in range(0, len(body), 188):
        assert body[offset] == 0x47

    # Command injection / non-integer LCN attempts rejected
    for bad_lcn in ("101;id", "101$(whoami)", "abc", "-1", "101|cat"):
        resp = client.get(f"/stream/{bad_lcn}")
        assert resp.status_code == 400

    # Unknown numeric LCN returns 404
    assert client.get("/stream/9999").status_code == 404


# ---------------------------------------------------------------------------
# 3. Authentication, CSRF, Rate Limiting, & Secret Isolation
# ---------------------------------------------------------------------------
def test_auth_csrf_rate_limit_and_secret_isolation(isolated_app) -> None:
    _, client, data_dir, _ = isolated_app

    # Before setup: admin routes are locked (403)
    assert client.get("/api/config").status_code == 403
    assert client.post("/api/scan").status_code == 403

    # Weak password rejected (< 10 chars)
    assert client.post("/api/auth/setup", json={"password": "short"}).status_code == 422

    # First-boot setup succeeds and writes auth.json with 0600 permissions
    csrf = _setup_and_login(client, "ValidAdminPass123!")
    auth_file = data_dir / "auth.json"
    assert auth_file.exists()
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    auth_json = json.loads(auth_file.read_text(encoding="utf-8"))
    assert auth_json["kdf"] == "scrypt"
    assert "ValidAdminPass123!" not in auth_file.read_text(encoding="utf-8")

    # Authenticated GET works
    cfg_resp = client.get("/api/config")
    assert cfg_resp.status_code == 200
    cfg = cfg_resp.json()
    assert cfg["github_token_configured"] is False

    # POST without CSRF token is rejected (403)
    no_csrf = client.post("/api/config", json={k: v for k, v in cfg.items() if k in {
        "friendly_name", "device_id", "region", "dvb_adapter", "dvb_frontend", "port",
        "lan_only_media", "ssdp_enabled", "github_repo", "auto_update_enabled",
        "gdrive_backup_enabled", "gdrive_rclone_remote", "gdrive_rclone_config_path",
    }})
    assert no_csrf.status_code == 403

    # POST with valid CSRF stores GitHub PAT in secrets.json (0600), masked in GET /api/config
    payload = {
        "friendly_name": "SatBridge Living Room",
        "device_id": "ABCDEF01",
        "region": "england_hd_west_midlands",
        "dvb_adapter": 0,
        "dvb_frontend": 0,
        "port": 5004,
        "lan_only_media": True,
        "ssdp_enabled": True,
        "github_repo": "skull900r/satbridge",
        "auto_update_enabled": False,
        "gdrive_backup_enabled": False,
        "gdrive_rclone_remote": "gdrive:Backups/SatBridge/snapshots",
        "gdrive_rclone_config_path": "/opt/satbridge/data/rclone.conf",
        "github_token": "ghp_1234567890abcdefSECRET9876",
    }
    upd = client.post("/api/config", json=payload, headers={"X-CSRF-Token": csrf})
    assert upd.status_code == 200
    upd_json = upd.json()
    assert upd_json["github_token_configured"] is True
    assert upd_json["github_token_preview"] == "ghp_****9876"
    assert "SECRET9876" not in json.dumps(upd_json)

    secrets_file = data_dir / "secrets.json"
    assert secrets_file.exists()
    assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600
    assert "SECRET9876" not in (data_dir / "config.json").read_text(encoding="utf-8")

    # Command-injection / invalid repo / invalid rclone remote rejected by Pydantic validators
    bad_payload = dict(payload)
    bad_payload["github_repo"] = "evil/repo;rm -rf /"
    assert client.post("/api/config", json=bad_payload, headers={"X-CSRF-Token": csrf}).status_code == 422

    # Diagnostic channel probe (authenticated + CSRF)
    probe_ok = client.post("/api/diagnostics/probe/101", headers={"X-CSRF-Token": csrf})
    assert probe_ok.status_code == 200
    probe_json = probe_ok.json()
    assert probe_json["ok"] is True
    assert probe_json["bytes"] > 0
    assert probe_json["sync_valid"] is True
    assert client.post("/api/diagnostics/probe/101;id", headers={"X-CSRF-Token": csrf}).status_code == 400

    # Verify _cleanup_stream left tuner idle with bytes_streamed recorded
    status_after_probe = client.get("/api/status").json()["tuner"]
    assert status_after_probe["state"] == "idle"
    assert status_after_probe["active_client"] is None
    assert status_after_probe["bytes_streamed"] > 0

    # In-app logs & manual tuner reset
    logs_resp = client.get("/api/logs?limit=50")
    assert logs_resp.status_code == 200
    assert isinstance(logs_resp.json()["lines"], list)
    reset_resp = client.post("/api/tuner/reset", headers={"X-CSRF-Token": csrf})
    assert reset_resp.status_code == 200
    assert reset_resp.json()["state"] == "idle"
    usb_resp = client.post("/api/tuner/usb-reset", headers={"X-CSRF-Token": csrf})
    assert usb_resp.status_code == 200
    assert usb_resp.json()["status"] == "usb_reset_triggered"
    assert (data_dir / ".usb-reset-trigger").exists()

    bad_rclone = dict(payload)
    bad_rclone["gdrive_rclone_remote"] = "gdrive:../escape;id"
    assert client.post("/api/config", json=bad_rclone, headers={"X-CSRF-Token": csrf}).status_code == 422

    # Logout and test login rate limiting (5 attempts/min -> 6th returns 429)
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    for _ in range(5):
        r = client.post("/api/auth/login", json={"password": "WrongPassword!"})
        assert r.status_code == 401
    r_limited = client.post("/api/auth/login", json={"password": "WrongPassword!"})
    assert r_limited.status_code == 429


# ---------------------------------------------------------------------------
# 4. LAN Subnet Filtering Middleware
# ---------------------------------------------------------------------------
@pytest.mark.anyio
async def test_lan_subnet_filtering(tmp_path: Path) -> None:
    assert is_private_lan_ip("127.0.0.1") is True
    assert is_private_lan_ip("10.0.0.5") is True
    assert is_private_lan_ip("172.16.4.2") is True
    assert is_private_lan_ip("192.168.1.42") is True
    assert is_private_lan_ip("169.254.10.20") is True
    assert is_private_lan_ip("8.8.8.8") is False
    assert is_private_lan_ip("203.0.113.9") is False

    app = create_app(data_dir=tmp_path / "data", base_dir=tmp_path / "base")
    # Public IP blocked on media routes when lan_only_media=True
    transport_pub = httpx.ASGITransport(app=app, client=("203.0.113.9", 54321))
    async with httpx.AsyncClient(transport=transport_pub, base_url="http://satbridge.local") as ac:
        resp = await ac.get("/discover.json")
        assert resp.status_code == 403
        assert "private LAN" in resp.json()["detail"]

    # Private LAN IP allowed
    transport_lan = httpx.ASGITransport(app=app, client=("192.168.1.50", 54321))
    async with httpx.AsyncClient(transport=transport_lan, base_url="http://satbridge.local") as ac:
        resp = await ac.get("/discover.json")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 5. Freesat Encrypted Channel Exclusion & Huffman Decoder
# ---------------------------------------------------------------------------
def test_freesat_encrypted_exclusion_and_huffman() -> None:
    raw = [
        {"lcn": 101, "name": "BBC One HD", "service_id": 6941, "free_ca_mode": 0},
        {"lcn": 301, "name": "Encrypted Movie", "service_id": 9001, "free_ca_mode": 1},
        {"lcn": 302, "name": "Flagged Encrypted", "service_id": 9002, "encrypted": True},
    ]
    mapped = filter_and_map_services(raw, "england_hd_west_midlands")
    assert [c.lcn for c in mapped] == [101]
    assert mapped[0].category == "Entertainment"
    assert mapped[0].epg_id == "6941"
    assert mapped[0].logo_url == "/static/logos/bbc-one.svg"

    assert classify_lcn_category(101) == "Entertainment"
    assert classify_lcn_category(200) == "News"
    assert classify_lcn_category(305) == "Movies"
    assert classify_lcn_category(410) == "Lifestyle"
    assert classify_lcn_category(502) == "Music"
    assert classify_lcn_category(601) == "Kids"
    assert classify_lcn_category(700) == "Radio"
    assert classify_lcn_category(999) == "General"

    # Plain UTF-8 DVB text (0x15 prefix) and Freesat Huffman (0x1F prefix)
    assert decode_freesat_huffman(b"\x15BBC News") == "BBC News"
    # Table 1 bits: "0110" ('t') + "010" ('e') + "1011" ('s') + "0110" ('t') + "111111" (STOP)
    bits = "011001010110110111111000"
    payload = bytes([0x1F, 0x01]) + int(bits, 2).to_bytes(3, "big")
    assert decode_freesat_huffman(payload) == "test"

    # Real TSDuck #nodes NIT + SDT + BAT (tag 211 / 0xD3) parsing
    sample_tsduck = [
        {
            "#name": "NIT",
            "#nodes": [
                {
                    "#name": "transport_stream",
                    "transport_stream_id": 2017,
                    "original_network_id": 2,
                    "#nodes": [
                        {
                            "#name": "satellite_delivery_system_descriptor",
                            "frequency": "12,032,000,000",
                            "polarization": "horizontal",
                            "symbol_rate": "29,500,000",
                            "modulation_system": "DVB-S2",
                            "modulation_type": "8PSK",
                            "fec_inner": "2/3",
                        }
                    ],
                }
            ],
        },
        {
            "#name": "SDT",
            "transport_stream_id": 2017,
            "original_network_id": 2,
            "#nodes": [
                {
                    "#name": "service",
                    "service_id": 52474,
                    "ca_mode": False,
                    "#nodes": [{"#name": "service_descriptor", "service_name": "Test Freesat HD"}],
                }
            ],
        },
        {
            "#name": "BAT",
            "bouquet_id": 272,
            "#nodes": [
                {
                    "#name": "transport_stream",
                    "transport_stream_id": 2017,
                    "#nodes": [
                        {
                            "#name": "generic_descriptor",
                            "tag": 211,
                            "#nodes": ["CC FA 1B 62 04 C0 9A FF FF"],
                        }
                    ],
                }
            ],
        },
    ]
    parsed_raw = parse_tsduck_tables_json(sample_tsduck, bouquet_id=272, region_id=11)
    assert len(parsed_raw) == 1
    assert parsed_raw[0]["lcn"] == 154
    assert parsed_raw[0]["name"] == "Test Freesat HD"
    assert parsed_raw[0]["frequency_khz"] == 12032000
    assert parsed_raw[0]["polarization"] == "H"

    # Exact regional match (region_id=5) must win LCN 101 over an earlier 0xFFFF fallback
    regional_tsduck = [
        {
            "#name": "SDT",
            "transport_stream_id": 2017,
            "#nodes": [
                {"#name": "service", "service_id": 10363, "ca_mode": False, "#nodes": [{"#name": "service_descriptor", "service_name": "BBC ONE Ln HD"}]},
                {"#name": "service", "service_id": 8941, "ca_mode": False, "#nodes": [{"#name": "service_descriptor", "service_name": "BBC ONE WMHD"}]},
            ],
        },
        {
            "#name": "BAT",
            "bouquet_id": 272,
            "#nodes": [
                {
                    "#name": "transport_stream",
                    "transport_stream_id": 2017,
                    "#nodes": [
                        {
                            "#name": "generic_descriptor",
                            "tag": 211,
                            # 10363 (0x287B) -> LCN 101 @ 0xFFFF; 8941 (0x22ED) -> LCN 101 @ region 5
                            "#nodes": ["28 7B 00 01 04 C0 65 FF FF 22 ED 00 02 04 C0 65 00 05"],
                        }
                    ],
                }
            ],
        },
    ]
    reg_mapped = filter_and_map_services(parse_tsduck_tables_json(regional_tsduck, bouquet_id=272, region_id=5), "england_hd_west_midlands")
    assert len(reg_mapped) == 1
    assert reg_mapped[0].lcn == 101
    assert reg_mapped[0].name == "BBC ONE WMHD"

    sample_eit = [
        {
            "#name": "EIT",
            "service_id": 6308,
            "#nodes": [
                {
                    "#name": "event",
                    "start_time": "2026-12-10 11:00:00",
                    "duration": "01:00:00",
                    "#nodes": [
                        {
                            "#name": "short_event_descriptor",
                            "#nodes": [
                                {"#name": "event_name", "#nodes": ["Live Commons Business Questions"]},
                                {"#name": "text", "#nodes": ["Coverage from Westminster."]},
                            ],
                        }
                    ],
                }
            ],
        }
    ]
    progs = parse_tsduck_eit_json(sample_eit)
    assert len(progs) == 1
    assert progs[0]["channel"] == "6308"
    assert progs[0]["title"] == "Live Commons Business Questions"
    assert progs[0]["desc"] == "Coverage from Westminster."


# ---------------------------------------------------------------------------
# 6. Backup / Restore Round-Trip, Malicious Archive Rejection, & Mock GDrive
# ---------------------------------------------------------------------------
def test_backup_restore_malicious_rejection_and_gdrive_sync(isolated_app) -> None:
    app, client, data_dir, _ = isolated_app
    csrf = _setup_and_login(client)

    # Set a secret token first to verify default export omits secrets
    cfg = client.get("/api/config").json()
    base_cfg = {
        "friendly_name": "Original Appliance",
        "device_id": cfg["device_id"],
        "region": cfg["region"],
        "dvb_adapter": cfg["dvb_adapter"],
        "dvb_frontend": cfg["dvb_frontend"],
        "port": cfg["port"],
        "lan_only_media": True,
        "ssdp_enabled": True,
        "github_repo": cfg["github_repo"],
        "auto_update_enabled": False,
        "gdrive_backup_enabled": True,
        "gdrive_rclone_remote": cfg["gdrive_rclone_remote"],
        "gdrive_rclone_config_path": cfg["gdrive_rclone_config_path"],
        "github_token": "ghp_topsecret_do_not_export_1234",
    }
    save_r = client.post("/api/config", json=base_cfg, headers={"X-CSRF-Token": csrf})
    assert save_r.status_code == 200
    assert save_r.json()["gdrive_sync"]["synced"] is True
    assert save_r.json()["gdrive_sync"]["mock"] is True

    # Default export excludes auth.json & secrets.json
    exp = client.get("/api/backup/export")
    assert exp.status_code == 200
    backup_bytes = exp.content
    with tarfile.open(fileobj=io.BytesIO(backup_bytes), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert "manifest.json" in names
    assert "config.json" in names
    assert "auth.json" not in names
    assert "secrets.json" not in names

    # include_secrets=true includes auth.json & secrets.json
    exp_sec = client.get("/api/backup/export?include_secrets=true")
    with tarfile.open(fileobj=io.BytesIO(exp_sec.content), mode="r:gz") as tf:
        sec_names = set(tf.getnames())
    assert "auth.json" in sec_names
    assert "secrets.json" in sec_names

    # Change friendly_name, then restore original backup
    mutated = dict(base_cfg, friendly_name="Modified Name")
    mutated.pop("github_token")
    assert client.post("/api/config", json=mutated, headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/config").json()["friendly_name"] == "Modified Name"

    rest = client.post(
        "/api/backup/restore",
        files={"file": ("backup.tar.gz", backup_bytes, "application/gzip")},
        headers={"X-CSRF-Token": csrf},
    )
    assert rest.status_code == 200, rest.text
    assert client.get("/api/config").json()["friendly_name"] == "Original Appliance"

    # Pre-restore snapshot exists and can be restored via one-click endpoint
    snaps = client.get("/api/backup/snapshots").json()
    assert len(snaps["snapshots"]) >= 1
    assert snaps["gdrive"]["last_status"] == "ok (mock)"
    snap_id = snaps["snapshots"][0]["snapshot_id"]
    snap_rest = client.post(f"/api/backup/snapshots/{snap_id}/restore", headers={"X-CSRF-Token": csrf})
    assert snap_rest.status_code == 200
    assert client.get("/api/config").json()["friendly_name"] == "Modified Name"

    # Manual GDrive sync endpoint
    gd = client.post("/api/backup/sync-gdrive", headers={"X-CSRF-Token": csrf})
    assert gd.status_code == 200
    assert gd.json()["synced"] is True

    # Malicious archive 1: path traversal
    mal_traversal = _make_tar_gz({"../escape.txt": b"pwned", "manifest.json": b'{"files":{}}'})
    r1 = client.post(
        "/api/backup/restore",
        files={"file": ("evil.tar.gz", mal_traversal, "application/gzip")},
        headers={"X-CSRF-Token": csrf},
    )
    assert r1.status_code == 400

    # Malicious archive 2: symlink member
    mal_symlink = _make_tar_gz({"manifest.json": b'{"files":{}}'}, symlinks={"config.json": "/etc/passwd"})
    r2 = client.post(
        "/api/backup/restore",
        files={"file": ("symlink.tar.gz", mal_symlink, "application/gzip")},
        headers={"X-CSRF-Token": csrf},
    )
    assert r2.status_code == 400

    # Malicious archive 3: SHA-256 tamper mismatch
    tampered_cfg = b'{"friendly_name":"Tampered"}'
    bad_manifest = json.dumps({"files": {"config.json": "0" * 64}}).encode("utf-8")
    mal_sha = _make_tar_gz({"config.json": tampered_cfg, "manifest.json": bad_manifest})
    r3 = client.post(
        "/api/backup/restore",
        files={"file": ("tampered.tar.gz", mal_sha, "application/gzip")},
        headers={"X-CSRF-Token": csrf},
    )
    assert r3.status_code == 400
    assert "SHA-256" in r3.json()["detail"]

    # Conflict (409) when tuner is busy
    app.state.tuner_manager._state = "streaming"
    try:
        r_busy = client.post(
            "/api/backup/restore",
            files={"file": ("backup.tar.gz", backup_bytes, "application/gzip")},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_busy.status_code == 409
    finally:
        app.state.tuner_manager._state = "idle"


# ---------------------------------------------------------------------------
# 7. Public & Private GitHub Release Self-Updater Lifecycle
# ---------------------------------------------------------------------------
def test_self_updater_public_private_and_rollback(isolated_app) -> None:
    app, client, data_dir, _ = isolated_app
    csrf = _setup_and_login(client)

    # Public check (no PAT)
    chk_pub = client.get("/api/update/check")
    assert chk_pub.status_code == 200
    info = chk_pub.json()
    assert info["current_version"] == "1.1.6"
    assert info["latest_version"] == "1.2.0"
    assert info["update_available"] is True
    assert info["is_private_auth"] is False

    # Configure PAT -> private auth indicator becomes True
    cfg = client.get("/api/config").json()
    client.post(
        "/api/config",
        json={
            "friendly_name": cfg["friendly_name"],
            "device_id": cfg["device_id"],
            "region": cfg["region"],
            "dvb_adapter": 0,
            "dvb_frontend": 0,
            "port": 5004,
            "lan_only_media": True,
            "ssdp_enabled": True,
            "github_repo": "skull900r/satbridge",
            "auto_update_enabled": False,
            "gdrive_backup_enabled": False,
            "gdrive_rclone_remote": cfg["gdrive_rclone_remote"],
            "gdrive_rclone_config_path": cfg["gdrive_rclone_config_path"],
            "github_token": "github_pat_private_repo_token_9999",
        },
        headers={"X-CSRF-Token": csrf},
    )
    chk_priv = client.get("/api/update/check")
    assert chk_priv.status_code == 200
    assert chk_priv.json()["is_private_auth"] is True

    # Apply refused with 409 when tuner is streaming
    app.state.tuner_manager._state = "streaming"
    try:
        r_conflict = client.post("/api/update/apply", json={"force": False}, headers={"X-CSRF-Token": csrf})
        assert r_conflict.status_code == 409
    finally:
        app.state.tuner_manager._state = "idle"

    # Apply succeeds: SHA-256 verified, app snapshot created, .restart-trigger touched
    r_apply = client.post("/api/update/apply", json={"force": False}, headers={"X-CSRF-Token": csrf})
    assert r_apply.status_code == 200, r_apply.text
    applied = r_apply.json()
    assert applied["status"] == "applied"
    assert applied["target_version"] == "1.2.0"
    assert len(applied["sha256_verified"]) == 64
    assert applied["restart_triggered"] is True
    assert (data_dir / ".restart-trigger").exists()
    assert (data_dir / "app_backups" / applied["backup_snapshot"]).is_dir()

    # Rollback restores previous snapshot and touches .restart-trigger
    r_rb = client.post("/api/update/rollback", headers={"X-CSRF-Token": csrf})
    assert r_rb.status_code == 200, r_rb.text
    assert r_rb.json()["status"] == "rolled_back"
    assert r_rb.json()["restored_snapshot"] == applied["backup_snapshot"]
