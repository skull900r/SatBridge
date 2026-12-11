"""FastAPI application: HDHomeRun/IPTV media plane, MPEG-TS streamer, and secured management API."""

from __future__ import annotations

import argparse
import collections
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.backup import BackupConflictError, BackupError, BackupManager
from app.config import AppConfig, ConfigStore, SecretsConfig, get_base_dir, get_data_dir, is_mock_mode
from app.freesat import FreesatScanner
from app.security import AuthManager, SecurityMiddleware
from app.ssdp import SSDPResponder
from app.tuner import TunerManager
from app.updater import UpdateConflictError, UpdateError, UpdateManager
from app.version import APP_NAME, __version__


class _RingBufferLogHandler(logging.Handler):
    """Thread-safe in-memory ring buffer capturing SatBridge & Uvicorn logs for the dashboard."""

    def __init__(self, maxlen: int = 300) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._records: Deque[str] = collections.deque(maxlen=maxlen)
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            with self._lock:
                self._records.append(msg)
        except Exception:
            pass

    def tail(self, limit: int = 150) -> List[str]:
        with self._lock:
            items = list(self._records)
        return items[-max(1, min(limit, len(items) or 1)) :] if items else []


_LOG_BUFFER = _RingBufferLogHandler(maxlen=300)
for _logger_name in ("satbridge", "uvicorn.error", "uvicorn.access"):
    _lg = logging.getLogger(_logger_name)
    if _lg.level == logging.NOTSET:
        _lg.setLevel(logging.INFO)
    if _LOG_BUFFER not in _lg.handlers:
        _lg.addHandler(_LOG_BUFFER)


class PasswordPayload(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class ConfigUpdatePayload(AppConfig):
    """Config update model supporting optional GitHub PAT rotation without exposing raw secrets."""

    github_token: Optional[str] = Field(default=None, max_length=256)
    clear_github_token: bool = Field(default=False)


class ScanPayload(BaseModel):
    region: Optional[str] = Field(default=None)


class UpdateApplyPayload(BaseModel):
    force: bool = Field(default=False)


def _base_url(request: Request) -> str:
    scheme = request.url.scheme
    host = request.headers.get("host") or f"127.0.0.1:{request.url.port or 5004}"
    return f"{scheme}://{host}"


def create_app(
    data_dir: Optional[Path] = None,
    base_dir: Optional[Path] = None,
) -> FastAPI:
    """Create and wire a SatBridge FastAPI application instance."""
    resolved_base = base_dir or get_base_dir()
    resolved_data = data_dir or get_data_dir()

    config_store = ConfigStore(data_dir=resolved_data)
    auth_manager = AuthManager(data_dir=resolved_data)
    tuner_manager = TunerManager(config_store=config_store)
    freesat_scanner = FreesatScanner(config_store=config_store)
    backup_manager = BackupManager(config_store=config_store)
    update_manager = UpdateManager(config_store=config_store, base_dir=resolved_base)
    ssdp_responder = SSDPResponder(config_store=config_store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Ensure config exists and seed mock lineup on first boot in mock mode
        config_store.load_config()
        if is_mock_mode() and not config_store.load_channels().channels:
            await freesat_scanner.scan()
        await ssdp_responder.start()
        try:
            yield
        finally:
            await ssdp_responder.stop()
            await tuner_manager.stop_all()

    app = FastAPI(
        title=APP_NAME,
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    # Expose managers on app.state for testing and diagnostics
    app.state.config_store = config_store
    app.state.auth_manager = auth_manager
    app.state.tuner_manager = tuner_manager
    app.state.freesat_scanner = freesat_scanner
    app.state.backup_manager = backup_manager
    app.state.update_manager = update_manager
    app.state.ssdp_responder = ssdp_responder

    app.add_middleware(SecurityMiddleware, config_store_getter=lambda: config_store)

    def require_admin(request: Request) -> Dict[str, object]:
        return auth_manager.require_admin(request)

    def require_admin_csrf(request: Request) -> Dict[str, object]:
        return auth_manager.require_admin_csrf(request)

    # ------------------------------------------------------------------
    # Dashboard UI (Zero-build vanilla HTML5/CSS3/ES6)
    # ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        static_file = Path(__file__).resolve().parent / "static" / "index.html"
        return HTMLResponse(content=static_file.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Media / HDHomeRun Endpoints (Unauthenticated, Private-LAN Guarded)
    # ------------------------------------------------------------------
    @app.get("/discover.json")
    async def hdhomerun_discover(request: Request) -> Dict[str, Any]:
        cfg = config_store.load_config()
        base = _base_url(request)
        return {
            "FriendlyName": cfg.friendly_name,
            "Manufacturer": "Silicondust",
            "ModelNumber": "HDHR4-2DT",
            "FirmwareName": "hdhomerun4_dvbt",
            "TunerCount": 1,
            "FirmwareVersion": __version__,
            "DeviceID": cfg.device_id,
            "DeviceAuth": "satbridge-local",
            "BaseURL": base,
            "LineupURL": f"{base}/lineup.json",
        }

    @app.get("/device.xml")
    async def hdhomerun_device_xml(request: Request) -> Response:
        cfg = config_store.load_config()
        base = _base_url(request)
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
            "  <specVersion><major>1</major><minor>0</minor></specVersion>\n"
            f"  <URLBase>{xml_escape(base)}</URLBase>\n"
            "  <device>\n"
            "    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>\n"
            f"    <friendlyName>{xml_escape(cfg.friendly_name)}</friendlyName>\n"
            "    <manufacturer>Silicondust</manufacturer>\n"
            "    <modelName>HDHomeRun</modelName>\n"
            "    <modelNumber>HDHR4-2DT</modelNumber>\n"
            f"    <serialNumber>{xml_escape(cfg.device_id)}</serialNumber>\n"
            f"    <UDN>uuid:satbridge-{xml_escape(cfg.device_id)}</UDN>\n"
            "  </device>\n"
            "</root>\n"
        )
        return Response(content=xml, media_type="application/xml")

    @app.get("/lineup_status.json")
    async def hdhomerun_lineup_status() -> Dict[str, Any]:
        return {
            "ScanInProgress": 1 if tuner_manager.state == "scanning" else 0,
            "ScanPossible": 1,
            "Source": "Antenna",
            "SourceList": ["Antenna"],
        }

    @app.get("/lineup.json")
    async def hdhomerun_lineup(request: Request) -> list[Dict[str, Any]]:
        base = _base_url(request)
        channels = config_store.load_channels().channels
        return [
            {
                "GuideNumber": str(ch.lcn),
                "GuideName": ch.name,
                "HD": 1 if ch.hd else 0,
                "URL": f"{base}/stream/{ch.lcn}",
            }
            for ch in channels
            if not ch.encrypted
        ]

    @app.get("/static/logos/ch/{lcn}.svg")
    async def channel_badge_svg(lcn: str) -> Response:
        if not lcn.isdigit():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found.")
        ch = tuner_manager.resolve_channel(int(lcn))
        if ch is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found.")
        norm = ch.name.lower()
        cat_colors = {
            "Entertainment": "#1e3a8a",
            "News": "#991b1b",
            "Movies": "#581c87",
            "Lifestyle": "#0f766e",
            "Music": "#9d174d",
            "Kids": "#b45309",
            "Radio": "#334155",
        }
        if norm.startswith("bbc"):
            bg = "#991b1b"
        elif norm.startswith(("itv", "stv", "utv")):
            bg = "#0f766e"
        elif norm.startswith(("channel 4", "e4", "more4", "film4", "4seven")):
            bg = "#4c1d95"
        elif norm.startswith(("5", "channel 5")):
            bg = "#0369a1"
        elif norm.startswith("sky"):
            bg = "#312e81"
        else:
            bg = cat_colors.get(ch.category, "#1e293b")

        words = ch.name.strip().split()
        if len(words) >= 2 and len(ch.name) > 9:
            mid = max(1, len(words) // 2)
            line1 = xml_escape(" ".join(words[:mid])[:15])
            line2 = xml_escape(" ".join(words[mid:])[:15])
            text_svg = (
                f'<text x="60" y="64" text-anchor="middle" font-family="sans-serif" font-weight="700" font-size="15" fill="#ffffff">{line1}</text>'
                f'<text x="60" y="86" text-anchor="middle" font-family="sans-serif" font-weight="700" font-size="14" fill="#cbd5e1">{line2}</text>'
            )
        else:
            label = xml_escape(ch.name[:15])
            text_svg = (
                f'<text x="60" y="74" text-anchor="middle" font-family="sans-serif" font-weight="700" font-size="17" fill="#ffffff">{label}</text>'
            )
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
            f'<rect width="120" height="120" rx="18" fill="{bg}" stroke="#ffffff" stroke-opacity="0.18" stroke-width="3"/>'
            f'<text x="14" y="26" font-family="sans-serif" font-weight="700" font-size="14" fill="#94a3b8">{ch.lcn}</text>'
            f"{text_svg}"
            "</svg>\n"
        )
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/static/logos/{filename}")
    async def channel_logo(filename: str) -> Response:
        if not filename.endswith((".svg", ".png")) or "/" in filename or ".." in filename or "\\" in filename:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found.")
        logos_dir = (Path(__file__).resolve().parent / "static" / "logos").resolve()
        target = (logos_dir / filename).resolve()
        if target.parent != logos_dir or not target.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Logo not found.")
        media = "image/svg+xml" if filename.endswith(".svg") else "image/png"
        return Response(content=target.read_bytes(), media_type=media)

    @app.get("/playlist.m3u", response_class=PlainTextResponse)
    async def playlist_m3u(request: Request) -> PlainTextResponse:
        base = _base_url(request)
        channels = config_store.load_channels().channels
        lines = [f'#EXTM3U url-tvg="{base}/epg.xml" x-tvg-url="{base}/epg.xml"']
        for ch in channels:
            if ch.encrypted:
                continue
            logo_url = f"{base}{ch.logo_url}" if ch.logo_url.startswith("/") else ch.logo_url
            lines.append(
                f'#EXTINF:-1 tvg-id="{ch.service_id}" tvg-chno="{ch.lcn}" '
                f'tvg-name="{ch.name}" tvg-logo="{logo_url}" group-title="{ch.category}",{ch.name}'
            )
            lines.append(f"{base}/stream/{ch.lcn}")
        return PlainTextResponse("\n".join(lines) + "\n", media_type="audio/x-mpegurl")

    @app.get("/epg.xml")
    async def epg_xml() -> Response:
        if not config_store.epg_path.exists():
            if is_mock_mode():
                await freesat_scanner.scan()
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="EPG XML not generated yet. Run a Freesat scan first.",
                )
        return Response(
            content=config_store.epg_path.read_bytes(),
            media_type="application/xml",
        )

    @app.get("/stream/{lcn}")
    async def stream_channel(
        lcn: str,
        request: Request,
        mock_chunks: Optional[int] = Query(default=None, ge=1, le=500),
    ) -> StreamingResponse:
        # Strict integer LCN validation (rejects command injection / non-numeric input)
        if not lcn.isdigit():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Channel LCN must be a positive integer.",
            )
        lcn_int = int(lcn)
        if tuner_manager.resolve_channel(lcn_int) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unknown Freesat channel LCN: {lcn_int}",
            )
        if tuner_manager.state == "scanning":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Tuner is currently scanning.",
            )

        client_host = request.client.host if request.client else "unknown"
        limit = mock_chunks if is_mock_mode() else None
        return StreamingResponse(
            tuner_manager.stream_channel(
                lcn_int,
                client_host=client_host,
                max_chunks=limit,
                is_disconnected=request.is_disconnected,
            ),
            media_type="video/mp2t",
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------------
    # Authentication Endpoints
    # ------------------------------------------------------------------
    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> Dict[str, Any]:
        initialized = auth_manager.is_initialized()
        session = auth_manager.verify_session_cookie(request.cookies.get("satbridge_session"))
        return {
            "initialized": initialized,
            "authenticated": session is not None,
            "version": __version__,
            "mock_mode": is_mock_mode(),
        }

    @app.post("/api/auth/setup")
    async def auth_setup(payload: PasswordPayload, response: Response) -> Dict[str, Any]:
        auth_manager.setup_admin(payload.password)
        session_token, csrf_token = auth_manager.create_session()
        auth_manager.set_session_cookies(response, session_token, csrf_token)
        return {"status": "initialized", "authenticated": True, "csrf_token": csrf_token}

    @app.post("/api/auth/login")
    async def auth_login(payload: PasswordPayload, request: Request, response: Response) -> Dict[str, Any]:
        client_ip = request.client.host if request.client else "unknown"
        ok = auth_manager.authenticate(payload.password, client_ip)
        if not ok:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid admin password.",
            )
        session_token, csrf_token = auth_manager.create_session()
        auth_manager.set_session_cookies(response, session_token, csrf_token)
        return {"status": "authenticated", "authenticated": True, "csrf_token": csrf_token}

    @app.post("/api/auth/logout")
    async def auth_logout(
        response: Response,
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        auth_manager.clear_session_cookies(response)
        return {"status": "logged_out", "authenticated": False}

    # ------------------------------------------------------------------
    # Admin / Management Endpoints (Auth + CSRF on POST)
    # ------------------------------------------------------------------
    @app.get("/api/status")
    async def api_status(_session: Dict[str, object] = Depends(require_admin)) -> Dict[str, Any]:
        cfg = config_store.load_config()
        channels_file = config_store.load_channels()
        tuner_stat = await tuner_manager.get_status()
        return {
            "app_name": APP_NAME,
            "version": __version__,
            "mock_mode": is_mock_mode(),
            "region": cfg.region,
            "friendly_name": cfg.friendly_name,
            "channels_count": len([c for c in channels_file.channels if not c.encrypted]),
            "channels_updated_at": channels_file.updated_at,
            "ssdp_running": ssdp_responder.running,
            "tuner": tuner_stat.to_dict(),
            "app_backups": update_manager.list_app_backups(),
        }

    @app.get("/api/channels")
    async def api_channels(_session: Dict[str, object] = Depends(require_admin)) -> Dict[str, Any]:
        return config_store.load_channels().model_dump()

    @app.get("/api/config")
    async def get_config(_session: Dict[str, object] = Depends(require_admin)) -> Dict[str, Any]:
        return config_store.public_config_view()

    @app.post("/api/config")
    async def update_config(
        payload: ConfigUpdatePayload,
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        new_cfg = AppConfig.model_validate(
            payload.model_dump(exclude={"github_token", "clear_github_token"})
        )
        config_store.save_config(new_cfg)

        secrets = config_store.load_secrets()
        if payload.clear_github_token:
            secrets.github_token = None
            config_store.save_secrets(secrets)
        elif payload.github_token is not None and payload.github_token.strip():
            secrets.github_token = payload.github_token.strip()
            config_store.save_secrets(secrets)

        gdrive_result = None
        if new_cfg.gdrive_backup_enabled:
            gdrive_result = await backup_manager.sync_snapshot_to_gdrive()

        view = config_store.public_config_view()
        view["gdrive_sync"] = gdrive_result
        return view

    @app.post("/api/scan")
    async def trigger_scan(
        payload: Optional[ScanPayload] = None,
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        if tuner_manager.is_busy():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot scan while tuner is {tuner_manager.state}.",
            )
        backup_manager.create_snapshot(reason="pre-scan", include_secrets=False)
        await tuner_manager.set_scanning(True)
        try:
            region = payload.region if payload and payload.region else None
            channels_file, count = await freesat_scanner.scan(region=region)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc
        finally:
            await tuner_manager.set_scanning(False)

        return {
            "status": "completed",
            "region": channels_file.region,
            "channels_found": count,
            "updated_at": channels_file.updated_at,
        }

    @app.post("/api/diagnostics/probe/{lcn}")
    async def probe_channel(
        lcn: str,
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        if not lcn.isdigit():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Channel LCN must be a positive integer.")
        lcn_int = int(lcn)
        if tuner_manager.resolve_channel(lcn_int) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown Freesat channel LCN: {lcn_int}")
        if tuner_manager.is_busy():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot probe while tuner is {tuner_manager.state}.",
            )
        return await tuner_manager.probe_channel(lcn_int)

    @app.get("/api/logs")
    async def get_logs(
        limit: int = Query(default=150, ge=10, le=300),
        _session: Dict[str, object] = Depends(require_admin),
    ) -> Dict[str, Any]:
        return {"lines": _LOG_BUFFER.tail(limit=limit)}

    @app.post("/api/tuner/reset")
    async def reset_tuner(
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        return await tuner_manager.force_reset()

    @app.post("/api/tuner/usb-reset")
    async def reset_usb_tuner(
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        return await tuner_manager.reset_usb()

    # ------------------------------------------------------------------
    # Backup, Restore, Snapshots & Google Drive rclone Sync
    # ------------------------------------------------------------------
    @app.get("/api/backup/export")
    async def backup_export(
        include_secrets: bool = Query(default=False),
        _session: Dict[str, object] = Depends(require_admin),
    ) -> Response:
        filename, archive_bytes = backup_manager.export_backup(include_secrets=include_secrets)
        return Response(
            content=archive_bytes,
            media_type="application/gzip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/backup/restore")
    async def backup_restore(
        file: UploadFile = File(...),
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        archive_bytes = await file.read()
        try:
            result = backup_manager.restore_backup(archive_bytes, tuner_busy=tuner_manager.is_busy())
        except BackupConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except BackupError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"status": "restored", **result}

    @app.get("/api/backup/snapshots")
    async def backup_snapshots(_session: Dict[str, object] = Depends(require_admin)) -> Dict[str, Any]:
        return backup_manager.list_snapshots()

    @app.post("/api/backup/snapshots/{snapshot_id}/restore")
    async def restore_local_snapshot(
        snapshot_id: str,
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        try:
            result = backup_manager.restore_snapshot(snapshot_id, tuner_busy=tuner_manager.is_busy())
        except BackupConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except BackupError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"status": "restored", **result}

    @app.post("/api/backup/sync-gdrive")
    async def sync_gdrive(
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        return await backup_manager.sync_snapshot_to_gdrive(force=True)

    # ------------------------------------------------------------------
    # Self-Updater & Restart Endpoints
    # ------------------------------------------------------------------
    @app.get("/api/update/check")
    async def update_check(_session: Dict[str, object] = Depends(require_admin)) -> Dict[str, Any]:
        try:
            return await update_manager.check_for_update()
        except UpdateError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    @app.post("/api/update/apply")
    async def update_apply(
        payload: Optional[UpdateApplyPayload] = None,
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        force = bool(payload.force) if payload else False
        try:
            return await update_manager.apply_update(tuner_busy=tuner_manager.is_busy(), force=force)
        except UpdateConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except UpdateError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @app.post("/api/update/rollback")
    async def update_rollback(
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        try:
            return update_manager.rollback_update()
        except UpdateError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @app.post("/api/system/restart")
    async def system_restart(
        _session: Dict[str, object] = Depends(require_admin_csrf),
    ) -> Dict[str, Any]:
        update_manager.touch_restart_trigger()
        return {"status": "restart_triggered"}

    return app


app = create_app()


def main() -> None:
    """CLI entrypoint supporting --dev (auto-enables mock mode if /dev/dvb/adapter0 is absent)."""
    import uvicorn

    parser = argparse.ArgumentParser(description="Run SatBridge Freesat Appliance")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=5004, help="Bind port (default: 5004)")
    parser.add_argument("--dev", action="store_true", help="Enable dev mode (mock fallback if no DVB device)")
    args = parser.parse_args()

    if args.dev:
        os.environ["SATBRIDGE_DEV"] = "1"

    uvicorn.run("app.main:app", host=args.host, port=args.port, reload=False)


if __name__ == "__main__":
    main()
